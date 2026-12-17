"""Azure CLI provider primitives. No SDK or ambient credential dependency."""
import json
import ipaddress
import os
import re
import shutil
import subprocess
import tempfile
import time

# Files that carry an `az login` session. Extensions and command logs stay behind.
CLI_SESSION_FILES = (
    'azureProfile.json', 'msal_token_cache.json', 'msal_token_cache.bin',
    'clouds.config', 'config', 'az.json', 'az.sess',
)


class AzureError(Exception):
    def __init__(self, message, diagnostic=None):
        super().__init__(message)
        self.diagnostic = diagnostic or {}


def owned(group, project):
    return group.get('tags', {}).get('agnosticd_project') == project


def validate_names(settings, sandbox_group):
    groups = [settings[k] for k in ('infra_group', 'cluster_group')]
    groups.append(settings['cluster_group'] + '-managed')
    if len(set(g.lower() for g in groups + [sandbox_group])) != 4:
        raise AzureError('Sandbox, infrastructure and cluster resource groups must be distinct')
    for name in groups + [settings['cluster_name']]:
        if not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}', name):
            raise AzureError('Invalid deployment resource name')


class Azure:
    def __init__(self, auth, config_dir, project, runner=None):
        self.auth, self.project, self.config_dir = auth, project, config_dir
        self.env = dict(os.environ, AZURE_CONFIG_DIR=config_dir,
                        AZURE_EXTENSION_USE_DYNAMIC_INSTALL='no')
        os.makedirs(config_dir, mode=0o700, exist_ok=True)
        os.chmod(config_dir, 0o700)
        self.runner = runner or subprocess.run
        self.changed = False

    def call(self, *args, missing=False):
        uses_current_subscription = args[:2] == ('account', 'list-locations')
        if uses_current_subscription:
            # list-locations rejects --subscription and uses the CLI's current
            # account. Select the supplied subscription in our private session;
            # account set receives the explicit subscription argument below.
            self.call('account', 'set')
        cmd = ['az'] + [str(a) for a in args]
        if args[:1] not in (('login',), ('version',)) and not uses_current_subscription:
            cmd += ['--subscription', self.auth['subscription_id']]
        cmd += ['--only-show-errors', '--output', 'json']
        result = self.runner(cmd, env=self.env, text=True, capture_output=True)
        if result.returncode:
            # Parse the reported code, not arbitrary mentions in the error message.
            header = re.search(r'^ERROR:\s*\(([A-Za-z0-9_]+)\)', result.stderr, re.MULTILINE)
            code_line = re.search(r'^Code:\s*([A-Za-z0-9_]+)\s*$', result.stderr, re.MULTILINE)
            code = (header or code_line).group(1) if header or code_line else result.stderr.strip()
            # Never confuse forbidden, bad credentials or network failures with absence.
            if missing and code in ('ResourceNotFound', 'ResourceGroupNotFound', 'ParentResourceNotFound',
                                    'DeploymentNotFound', 'NotFound'):
                return None
            message = result.stderr
            for key in ('password', 'app_id'):
                secret = self.auth.get(key) or ''
                if secret:
                    message = message.replace(secret, '<redacted>')
            raise AzureError(message)
        return json.loads(result.stdout) if result.stdout.strip() else None

    def login(self):
        if self.auth.get('auth_mode') == 'cli':
            self.import_cli_session()
            self.call('account', 'set')
            account = self.call('account', 'show')
            signed_in = (account or {}).get('id', '')
            if signed_in.lower() != self.auth['subscription_id'].lower():
                raise AzureError('Signed-in Azure subscription does not match azure_subscription')
            return
        self.call('login', '--service-principal', '--username', self.auth['app_id'],
                  '--password=' + self.auth['password'], '--tenant', self.auth['tenant'])

    def import_cli_session(self):
        """Copy an existing az login into this deployment's private CLI directory."""
        profile = os.path.join(self.config_dir, 'azureProfile.json')
        if os.path.isfile(profile):
            return
        source = self.auth.get('cli_config_dir') or ''
        if not source or not os.path.isfile(os.path.join(source, 'azureProfile.json')):
            raise AzureError('No Azure CLI login found. Run az login and set azure_cli_login_config_dir '
                             'to that Azure CLI configuration directory.')
        os.makedirs(self.config_dir, mode=0o700, exist_ok=True)
        os.chmod(self.config_dir, 0o700)
        for name in CLI_SESSION_FILES:
            src = os.path.join(source, name)
            if not os.path.isfile(src):
                continue
            dest = os.path.join(self.config_dir, name)
            shutil.copy2(src, dest)
            os.chmod(dest, 0o600)
        if not os.path.isfile(profile):
            raise AzureError('Azure CLI profile could not be copied from ' + source)

    def group(self, name, region, create=False):
        group = self.call('group', 'show', '--name', name, missing=True)
        if group and not owned(group, self.project):
            raise AzureError('Refusing unowned resource group: ' + name)
        if group is None and create:
            group = self.call('group', 'create', '--name', name, '--location', region,
                              '--tags', 'agnosticd_project=' + self.project)
            self.changed = True
        return group

    def delete_group(self, name, region):
        if self.group(name, region):
            self.call('group', 'delete', '--name', name, '--yes')
            self.changed = True

    def ensure_bastion_dns(self, settings, public_ip):
        record = self.call('network', 'dns', 'record-set', 'a', 'show', '-g', settings['sandbox_group'],
                           '-z', settings['dns_zone'], '-n', 'bastion', missing=True)
        metadata = (record or {}).get('metadata') or {}
        if record and metadata.get('agnosticd_project') != self.project:
            raise AzureError('Refusing unowned bastion DNS record')
        records = (record or {}).get('ARecords', (record or {}).get('aRecords', [])) or []
        desired_records = [{'ipv4Address': public_ip}]
        if record and records == desired_records:
            return
        if record and not record.get('etag'):
            raise AzureError('Bastion DNS record has no ETag; refusing an unconditional update')
        body = {'properties': {
            'TTL': (record or {}).get('TTL', (record or {}).get('ttl', 3600)),
            'metadata': dict(metadata, agnosticd_project=self.project),
            'ARecords': desired_records,
        }}
        url = ('https://management.azure.com/subscriptions/' + self.auth['subscription_id']
               + '/resourceGroups/' + settings['sandbox_group']
               + '/providers/Microsoft.Network/dnsZones/' + settings['dns_zone']
               + '/A/bastion?api-version=2018-05-01')
        condition = 'If-Match=' + record['etag'] if record else 'If-None-Match=*'
        # CLI add-record reconstructs the record set without metadata. Write both properties atomically.
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'dns-record.json')
            with open(path, 'w') as stream:
                json.dump(body, stream)
            os.chmod(path, 0o600)
            result = self.call('rest', '--method', 'put', '--url', url,
                               '--headers', condition, '--body', '@' + path)
        properties = result.get('properties', {})
        if properties.get('metadata', {}).get('agnosticd_project') != self.project:
            raise AzureError('Azure did not return the bastion DNS ownership metadata')
        self.changed = True

    def wait_cluster(self, settings):
        deadline = time.monotonic() + 7200
        while time.monotonic() < deadline:
            cluster = self.call('aro', 'show', '-g', settings['cluster_group'],
                                '-n', settings['cluster_name'])
            state = cluster['provisioningState']
            if state == 'Succeeded':
                return cluster
            if state not in ('Creating', 'Updating', 'AdminUpdating'):
                raise AzureError('ARO cluster state is ' + state + '; inspect Azure diagnostics before retrying')
            time.sleep(30)
        raise AzureError('Timed out waiting for ARO provisioning')

    def check_aro_size_change(self, settings):
        if self.group(settings['cluster_group'], settings['region']):
            if settings.get('hcp'):
                from ansible_collections.agnosticd.cloud_provider_azure.plugins.module_utils.hcp import HCP
                cluster = HCP(self, settings).show()
            else:
                cluster = self.call('aro', 'show', '-g', settings['cluster_group'],
                                    '-n', settings['cluster_name'], missing=True)
            if cluster is not None:
                raise AzureError('ARO node sizes can change only before cluster creation; '
                                 'set aro_master_vm_size and aro_worker_vm_size to their recorded values '
                                 'for an existing cluster')

    def check_region_change(self, settings):
        self.check_deployment_change(settings, 'Azure region', 'region')

    def check_deployment_change(self, settings, description='Azure deployment settings', archived='settings'):
        # Inspect archived groups before replacing their recorded cluster settings.
        # A failed initialization or completed destroy may leave only the archive.
        for name in (settings['infra_group'], settings['cluster_group'], settings['cluster_group'] + '-managed'):
            if self.group(name, settings['region']):
                raise AzureError('Cannot change ' + description + ' while a deployment resource group exists; '
                                 'restore the archived ' + archived + ' and complete destruction first: ' + name)

    def preflight(self, s):
        for provider in ('Microsoft.Compute', 'Microsoft.Storage', 'Microsoft.Network',
                         'Microsoft.Authorization', 'Microsoft.ManagedIdentity', 'Microsoft.RedHatOpenShift'):
            info = self.call('provider', 'show', '--namespace', provider)
            if info['registrationState'] != 'Registered':
                self.call('provider', 'register', '--namespace', provider, '--wait')
                self.changed = True
        versions = self.call('aro', 'get-versions', '--location', s['region'])
        if s['version'] not in versions:
            raise AzureError('ARO version is not available in this region: ' + s['version'])
        skus = self.call('vm', 'list-skus', '--location', s['region'], '--resource-type', 'virtualMachines', '--all')
        requirements = {}
        for field, count in (('master_size', 4), ('worker_size', s['worker_count'])):
            size = s[field]
            matches = [x for x in skus if x['name'] == size and not x.get('restrictions')]
            if not matches:
                candidates = [x for x in skus if x['name'] == size]
                reasons = []
                for candidate in candidates:
                    for restriction in candidate.get('restrictions', []):
                        info = restriction.get('restrictionInfo') or {}
                        reason = restriction.get('type', 'Unknown') + ': ' + restriction.get('reasonCode', 'Unknown')
                        if info.get('zones'):
                            reason += ' (zones ' + ', '.join(info['zones']) + ')'
                        reasons.append(reason)
                if not candidates:
                    reasons.append('SKU is not listed in the selected region')
                raise AzureError('Unavailable VM SKU: ' + size,
                                 {'kind': 'sku', 'setting': field, 'reasons': reasons})
            sku = matches[0]
            cores = int(next(x['value'] for x in sku['capabilities'] if x['name'] == 'vCPUs'))
            requirements[sku['family'].lower()] = requirements.get(sku['family'].lower(), 0) + cores * count
        usage = self.call('vm', 'list-usage', '--location', s['region'])
        requirements['cores'] = sum(requirements.values())
        for name, needed in requirements.items():
            quota = next((x for x in usage if x['name']['value'].lower() == name.lower()), None)
            available = int(quota['limit']) - int(quota['currentValue']) if quota else 0
            if quota is None or available < needed:
                raise AzureError('Insufficient or unavailable quota: ' + name,
                                 {'kind': 'quota', 'family': name, 'required': needed, 'available': available})

    def aro_install(self, s):
        networks = {k: ipaddress.ip_network(s[k]) for k in
                    ('vnet_cidr', 'master_cidr', 'worker_cidr', 'pod_cidr', 'service_cidr')}
        if any(n.version != 4 for n in networks.values()):
            raise AzureError('ARO requires IPv4 networks')
        if not all(networks[k].subnet_of(networks['vnet_cidr']) for k in ('master_cidr', 'worker_cidr')):
            raise AzureError('ARO subnets must belong to its VNet')
        if networks['master_cidr'].overlaps(networks['worker_cidr']):
            raise AzureError('ARO control-plane and worker subnets must not overlap')
        for left, right in (('vnet_cidr', 'pod_cidr'), ('vnet_cidr', 'service_cidr'), ('pod_cidr', 'service_cidr')):
            if networks[left].overlaps(networks[right]):
                raise AzureError('ARO machine, pod and service networks must not overlap')
        self.group(s['cluster_group'], s['region'], create=True)
        cluster = self.call('aro', 'show', '-g', s['cluster_group'], '-n', s['cluster_name'], missing=True)
        if cluster is None:
            self.preflight(s)
            self.call('network', 'vnet', 'create', '-g', s['cluster_group'], '-n', 'aro-vnet',
                      '--address-prefixes', s['vnet_cidr'])
            for name, cidr in (('master', s['master_cidr']), ('worker', s['worker_cidr'])):
                self.call('network', 'vnet', 'subnet', 'create', '-g', s['cluster_group'],
                          '--vnet-name', 'aro-vnet', '-n', name, '--address-prefixes', cidr,
                          '--disable-private-link-service-network-policies', 'true')
            args = ['aro', 'create', '-g', s['cluster_group'], '-n', s['cluster_name'],
                    '--location', s['region'], '--vnet', 'aro-vnet', '--vnet-resource-group', s['cluster_group'],
                    '--cluster-resource-group', s['cluster_group'] + '-managed', '--master-subnet', 'master',
                    '--worker-subnet', 'worker', '--version', s['version'],
                    '--master-vm-size', s['master_size'], '--worker-vm-size', s['worker_size'],
                    '--worker-count', s['worker_count'], '--worker-vm-disk-size-gb', s['worker_disk'],
                    '--pod-cidr', s['pod_cidr'], '--service-cidr', s['service_cidr'],
                    '--tags', 'agnosticd_project=' + self.project, '--no-wait']
            if s['identity_mode'] == 'managed_identity':
                args += ['--enable-managed-identity', 'true']
            else:
                args += ['--client-id', self.auth['app_id'], '--client-secret', self.auth['password']]
            with tempfile.TemporaryDirectory() as tmp:
                if s.get('pull_secret'):
                    secret = os.path.join(tmp, 'pull-secret')
                    with open(secret, 'w') as stream:
                        stream.write(json.dumps(s['pull_secret']) if isinstance(s['pull_secret'], dict) else s['pull_secret'])
                    os.chmod(secret, 0o600)
                    args += ['--pull-secret', secret]
                self.call(*args)
            self.changed = True
        cluster = self.wait_cluster(s)
        credentials = self.call('aro', 'list-credentials', '-g', s['cluster_group'], '-n', s['cluster_name'])
        return dict(cluster=cluster, credentials=credentials)

    def aro_destroy(self, s):
        if self.group(s['cluster_group'], s['region']):
            cluster = self.call('aro', 'show', '-g', s['cluster_group'], '-n', s['cluster_name'], missing=True)
            if cluster:
                self.call('aro', 'delete', '-g', s['cluster_group'], '-n', s['cluster_name'], '--yes')
                self.changed = True
            # All created identities and network-scoped role assignments live in this owned group.
            self.delete_group(s['cluster_group'], s['region'])

    def inventory(self, s):
        if not self.group(s['infra_group'], s['region']):
            return []
        vms = self.call('vm', 'list', '-g', s['infra_group'], '--show-details')
        return [vm for vm in vms if owned(vm, self.project)]

    def lifecycle(self, s, action):
        vms = self.inventory(s)
        if s['method'] == 'openshift_install' and self.group(s['cluster_group'], s['region']):
            vms += self.call('vm', 'list', '-g', s['cluster_group'], '--show-details')
        if action in ('start', 'stop'):
            for vm in vms:
                self.call('vm', 'start' if action == 'start' else 'deallocate', '--ids', vm['id'])
                self.changed = True
        cluster = None
        if s['method'] == 'aro' and self.group(s['cluster_group'], s['region']):
            if s.get('hcp'):
                from ansible_collections.agnosticd.cloud_provider_azure.plugins.module_utils.hcp import HCP
                cluster = HCP(self, s).show()
            else:
                cluster = self.call('aro', 'show', '-g', s['cluster_group'], '-n', s['cluster_name'], missing=True)
        return dict(vms=vms, cluster=cluster)
