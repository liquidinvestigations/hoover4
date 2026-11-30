#!/usr/bin/env python3
"""Write the Helm chart of the Cozystack application Hoover from one render of k3s/hoover/manifests.py.

Usage: hoover_chart.py <render.json> <zone id> <chart folder>

The render is the List of an installation with the store layout local, in which every store runs beside Hoover.
The zone id is the zone of that render, for example zone-alpha. The script replaces each value that belongs to that
zone or to the earlier k3s site with a chart value:

| Render value                          | Chart value                          |
|---------------------------------------|--------------------------------------|
| namespace hoover-<zone>               | the namespace of the release         |
| storage names <zone>-system, <zone>-c-  | storageId                          |
| host <zone>-hoover.<domain>           | host                                 |
| host <zone>-id.<domain>               | oidc.host (the identity of the zone) |
| registry.hoover.internal              | image.registry                       |
| storage class ssd-ext4                | storageClass                         |
| runtimeClassName kata                 | runtimeClass.untrusted (empty: none) |
| ingressClassName                      | ingress.className, ingress.annotations |
| ipBlock of the OIDC egress            | oidc.egressCidr                      |
| realm opendesk, client opendesk-hoover, claim opendesk_username of the sign-in proxy | oidc.realm, oidc.clientId, oidc.userIdClaim |

It also changes the render for a namespace that Hoover shares with other applications of the tenant:
- It drops the Namespace and the priorityClassName, because a chart of a tenant owns no cluster object.
- Each pod template gets the label hoover.dev/app=hoover. The policies namespace-only and egress-base, whose pod
  selectors match by absence, get that label in their selectors, so they select no pod of another application.
- An NFS dataset volume becomes a claim hoover-dataset-<name> of the values list datasets, which the chart creates.
- The Secrets hoover-runtime and oauth2-proxy, which k3s/hoover/setup.py local-secrets writes on the earlier site,
  become templates. A random value keeps the value of the existing Secret (Helm lookup).
- The sign-in proxy gets oidc.allowedGroups. With oidc.siteKeycloakClient.enabled, the chart also creates the client of
  the proxy in a Keycloak that the Keycloak operator of the site manages (KeycloakClient), with one generated secret.
  This serves a zone whose own identity service does not exist yet.

It also writes values.schema.json from the default values, and ../catalog/hoover.yaml, the ApplicationDefinition of
the kind Hoover. The definition takes the chart from the Flux source hoover-chart of the namespace cozy-system, which
each site creates with the address of its registry.
"""
import json
import re
import sys
from pathlib import Path

import yaml

APP_LABEL = {'hoover.dev/app': 'hoover'}
BROAD_POLICIES = ('namespace-only', 'egress-base')
RUNTIME = '__RUNTIME_UNTRUSTED__'


def placeholders(zone, domain):
    """Ordered string replacements: the longest names first."""
    return [
        (f'hoover-{zone}', '{{ .Release.Namespace }}'),
        (f'{zone}-hoover.{domain}', '{{ .Values.host }}'),
        (f'{zone}-id.{domain}', '{{ .Values.oidc.host }}'),
        (f'{zone}-system', '{{ .Values.storageId }}-system'),
        (f'{zone}-c-', '{{ .Values.storageId }}-c-'),
        (f'{zone}-exports', '{{ .Values.storageId }}-exports'),
        ('registry.hoover.internal', '{{ .Values.image.registry }}'),
        ('ssd-ext4', '{{ .Values.storageClass }}'),
    ]


def pod_spec(item):
    return item.get('spec', {}).get('template', {}).get('spec')


def convert(item, datasets, oidc_cidr):
    kind, name = item['kind'], item['metadata']['name']
    item['metadata'].pop('namespace', None)
    template = item.get('spec', {}).get('template')
    if template is not None:
        template.setdefault('metadata', {}).setdefault('labels', {}).update(APP_LABEL)
        spec = template['spec']
        spec.pop('priorityClassName', None)
        if spec.get('runtimeClassName') == 'kata':
            spec['runtimeClassName'] = RUNTIME
        nfs = {v['name']: v['nfs'] for v in spec.get('volumes', []) if 'nfs' in v}
        for volume in spec.get('volumes', []):
            if volume['name'] in nfs:
                dataset = volume['name'].removeprefix('data-')
                datasets.setdefault(dataset, {'readOnly': volume['nfs'].get('readOnly', False)})
                volume.pop('nfs')
                volume['persistentVolumeClaim'] = {'claimName': f'hoover-dataset-{dataset}',
                                                   'readOnly': datasets[dataset]['readOnly']}
    if kind == 'NetworkPolicy' and name in BROAD_POLICIES:
        item['spec']['podSelector'].setdefault('matchLabels', {}).update(APP_LABEL)
    if kind == 'NetworkPolicy' and name == 'egress-oidc':
        for rule in item['spec'].get('egress', []):
            for peer in rule.get('to', []):
                if 'ipBlock' in peer:
                    oidc_cidr.add(peer['ipBlock']['cidr'])
                    peer['ipBlock']['cidr'] = '__OIDC_CIDR__'
    if kind == 'Ingress':
        item['spec']['ingressClassName'] = '__INGRESS_CLASS__'
        item['metadata']['annotations'] = '__INGRESS_ANNOTATIONS__'
    return item


def dump(item, replacements):
    text = yaml.safe_dump(item, default_flow_style=False, sort_keys=False, width=1000)
    # A literal brace pair of the render, for example in a configuration file, stays literal in the template.
    text = text.replace('{{', '\x00').replace('}}', '\x01')
    text = text.replace('\x00', '{{ "{{" }}').replace('\x01', '{{ "}}" }}')
    for old, new in replacements:
        text = text.replace(old, new)
    text = re.sub(rf"^(\s*)runtimeClassName: {RUNTIME}$",
                  r"\1{{- with .Values.runtimeClass.untrusted }}\n\1runtimeClassName: {{ . }}\n\1{{- end }}",
                  text, flags=re.M)
    text = text.replace('__OIDC_CIDR__', '{{ .Values.oidc.egressCidr }}')
    text = text.replace('__INGRESS_CLASS__', '{{ .Values.ingress.className }}')
    text = text.replace('annotations: __INGRESS_ANNOTATIONS__', 'annotations: {{- toYaml .Values.ingress.annotations | nindent 4 }}')
    # The sign-in proxy configuration is one JSON text in a double-quoted YAML scalar (\" is a quote).
    text = text.replace('/realms/opendesk', '/realms/{{ .Values.oidc.realm }}')
    text = text.replace('\\"clientID\\": \\"opendesk-hoover\\"', '\\"clientID\\": \\"{{ .Values.oidc.clientId }}\\"')
    text = text.replace('\\"userIDClaim\\": \\"opendesk_username\\"', '\\"userIDClaim\\": \\"{{ .Values.oidc.userIdClaim }}\\"')
    text = text.replace('\\"scope\\": \\"openid\\",',
                        '\\"scope\\": \\"openid\\",\\n   \\"allowedGroups\\": {{ toJson .Values.oidc.allowedGroups | replace \"\\\"\" \"\\\\\\\"\" }},')
    return text


SECRETS = """\
{{- $runtime := (lookup "v1" "Secret" .Release.Namespace "hoover-runtime").data | default dict }}
{{- $proxy := (lookup "v1" "Secret" .Release.Namespace "oauth2-proxy").data | default dict }}
{{- $proxySecret := (get $runtime "proxy-secret") | default (randAlphaNum 64 | b64enc) }}
{{- $client := (lookup "v1" "Secret" .Release.Namespace .Values.oidc.clientSecretRef.name).data | default dict }}
{{- $clientSecret := (get $client .Values.oidc.clientSecretRef.key) | default (get $proxy "client-secret") }}
{{- if .Values.oidc.siteKeycloakClient.enabled }}
{{- $clientSecret = $clientSecret | default (randAlphaNum 48 | b64enc) }}
apiVersion: v1
kind: Secret
metadata:
  name: {{ .Values.oidc.clientSecretRef.name }}
type: Opaque
data:
  {{ .Values.oidc.clientSecretRef.key }}: {{ $clientSecret }}
---
# The client of the sign-in proxy in the Keycloak of the site (Keycloak operator, v1.edp.epam.com).
apiVersion: v1.edp.epam.com/v1
kind: KeycloakClient
metadata:
  name: {{ .Values.oidc.clientId }}
spec:
  clientId: {{ .Values.oidc.clientId }}
  name: {{ .Values.oidc.clientId }}
  realmRef: {{ toJson .Values.oidc.siteKeycloakClient.realmRef }}
  public: false
  clientAuthenticatorType: client-secret
  secret: ${{ .Values.oidc.clientSecretRef.name }}:{{ .Values.oidc.clientSecretRef.key }}
  standardFlowEnabled: true
  directAccess: false
  fullScopeAllowed: true
  defaultClientScopes: [profile, email, groups]
  redirectUris: [https://{{ .Values.host }}/oauth2/callback]
  webUrl: https://{{ .Values.host }}
  webOrigins: [https://{{ .Values.host }}]
---
{{- end }}
apiVersion: v1
kind: Secret
metadata:
  name: hoover-runtime
type: Opaque
data:
  # The store values of the local layout (k3s/hoover/setup.py COMPOSE_STORE_VALUES). The stores of the chart start with them.
  clickhouse-user: {{ "hoover4" | b64enc }}
  clickhouse-password: {{ "hoover4" | b64enc }}
  manticore-user: {{ "manticore" | b64enc }}
  manticore-password: {{ "manticore" | b64enc }}
  s3-access-key: {{ "hoover4-blobs-rw" | b64enc }}
  s3-secret-key: {{ "hoover4-garage-blob-secret-key-0" | b64enc }}
  garage-rpc-secret: {{ "cbc5a1dbd1c832a3bdcb0abff4e5ffc950035febf867de39e9b079cec8863e1d" | b64enc }}
  garage-admin-token: {{ "hoover4-garage-admin-token" | b64enc }}
  proxy-secret: {{ $proxySecret }}
  gpu-token: {{ .Values.gpu.token | b64enc }}
  mcp-shared-secret: {{ (get $runtime "mcp-shared-secret") | default (randAlphaNum 64 | b64enc) }}
  browser-fetch-token: {{ (get $runtime "browser-fetch-token") | default (randAlphaNum 64 | b64enc) }}
  factcheck-api-key: {{ "" | b64enc }}
---
apiVersion: v1
kind: Secret
metadata:
  name: oauth2-proxy
type: Opaque
data:
  # The client secret of Hoover in the identity service of the zone, from the Secret named by oidc.clientSecretRef.
  # With oidc.siteKeycloakClient.enabled this chart also writes that Secret, with the same value.
  client-secret: {{ $clientSecret | default "" | quote }}
  cookie-secret: {{ (get $proxy "cookie-secret") | default (randAlphaNum 32 | b64enc) }}
  proxy-secret: {{ $proxySecret }}
"""

REQUIRED = """\
{{- /* The values that each zone sets. An empty value stops the render. */}}
{{- $_ := required "storageId: the storage name of the zone" .Values.storageId }}
{{- $_ := required "host: the host name of the Hoover website" .Values.host }}
{{- $_ := required "image.registry: the registry of the Hoover images" .Values.image.registry }}
{{- $_ := required "ingress.className: the ingress class of the tenant" .Values.ingress.className }}
{{- $_ := required "oidc.host: the host of the identity service of the zone" .Values.oidc.host }}
{{- $_ := required "oidc.egressCidr: the address range of the identity service" .Values.oidc.egressCidr }}
"""

DATASETS = """\
{{- range $name, $dataset := .Values.datasets }}
---
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: hoover-dataset-{{ $name }}
  annotations:
    helm.sh/resource-policy: keep
spec:
  accessModes: [ReadWriteMany]
  storageClassName: {{ $dataset.storageClass | default $.Values.datasetStorageClass }}
  resources:
    requests:
      storage: {{ $dataset.size | default "10Gi" }}
{{- end }}
"""


def values(datasets):
    """The default values. A site and a zone set storageId, host, oidc.host, oidc.egressCidr and image.registry."""
    return {
        'storageId': '',
        'host': '',
        'image': {'registry': ''},
        'storageClass': 'local',
        'datasetStorageClass': 'replicated',
        'runtimeClass': {'untrusted': ''},
        'ingress': {'className': '', 'annotations': {}},
        'oidc': {'host': '', 'egressCidr': '', 'realm': 'opendesk', 'clientId': 'opendesk-hoover',
                 'userIdClaim': 'opendesk_username', 'allowedGroups': [],
                 'clientSecretRef': {'name': 'hoover-oidc-client', 'key': 'client-secret'},
                 'siteKeycloakClient': {'enabled': False, 'realmRef': {'kind': 'ClusterKeycloakRealm', 'name': ''}}},
        'gpu': {'token': ''},
        'datasets': {name: {'readOnly': d['readOnly'], 'size': '10Gi'} for name, d in sorted(datasets.items())},
    }


def schema(value):
    """A JSON schema of a default value: the type of each key, without a requirement."""
    if isinstance(value, dict) and not value:
        return {'type': 'object', 'additionalProperties': {'type': 'string'}, 'default': {}}
    if isinstance(value, dict):
        return {'type': 'object', 'properties': {k: schema(v) for k, v in value.items()}}
    if isinstance(value, list):
        return {'type': 'array', 'items': {'type': 'string'}, 'default': value}
    if isinstance(value, bool):
        return {'type': 'boolean', 'default': value}
    if isinstance(value, int):
        return {'type': 'integer', 'default': value}
    return {'type': 'string', 'default': value}


def definition(values_schema):
    """The ApplicationDefinition of the kind Hoover (format of the Cozystack v1.7 catalog)."""
    keys = [['apiVersion'], ['kind'], ['metadata'], ['metadata', 'name']] + [['spec', k] for k in values_schema['properties']]
    return {
        'apiVersion': 'cozystack.io/v1alpha1', 'kind': 'ApplicationDefinition', 'metadata': {'name': 'hoover'},
        'spec': {
            'application': {'kind': 'Hoover', 'singular': 'hoover', 'plural': 'hoovers',
                            'openAPISchema': json.dumps({'title': 'Chart Values', **values_schema}, separators=(',', ':'))},
            'dashboard': {'category': 'Investigation', 'singular': 'Hoover', 'plural': 'Hoover',
                          'description': 'Search and analysis of a document collection, with its stores',
                          'tags': ['search', 'documents'], 'keysOrder': keys},
            'release': {'chartRef': {'kind': 'OCIRepository', 'name': 'hoover-chart', 'namespace': 'cozy-system'},
                        'labels': {'sharding.fluxcd.io/key': 'tenants'}, 'prefix': 'hoover-'},
            'secrets': {'exclude': [], 'include': [{'resourceNames': ['oauth2-proxy']}]},
            'services': {'exclude': [], 'include': [{'resourceNames': ['oauth2-proxy', 'hoover-website']}]},
        },
    }


def main(render, zone, chart):
    items = json.loads(Path(render).read_text())['items']
    host = next(r['host'] for i in items if i['kind'] == 'Ingress' for r in i['spec']['rules'])
    domain = host.split('.', 1)[1]
    chart = Path(chart)
    templates = chart / 'templates'
    templates.mkdir(parents=True, exist_ok=True)
    for old in templates.glob('*.yaml'):
        old.unlink()
    datasets, oidc_cidr = {}, set()
    replacements = placeholders(zone, domain)
    count = 0
    for item in items:
        if item['kind'] == 'Namespace':
            continue
        item = convert(item, datasets, oidc_cidr)
        name = f"{item['kind'].lower()}-{item['metadata']['name']}.yaml"
        (templates / name).write_text(dump(item, replacements))
        count += 1
    (templates / 'secrets.yaml').write_text(SECRETS)
    (templates / 'datasets.yaml').write_text(DATASETS)
    (templates / 'required.yaml').write_text(REQUIRED)
    (chart / 'Chart.yaml').write_text(yaml.safe_dump({
        'apiVersion': 'v2', 'name': 'hoover', 'version': '0.1.2', 'type': 'application',
        'description': 'Hoover of one zone, with its stores, as a Cozystack application.'}, sort_keys=False))
    chart_values = values(datasets)
    (chart / 'values.yaml').write_text(yaml.safe_dump(chart_values, sort_keys=False))
    values_schema = schema(chart_values)
    (chart / 'values.schema.json').write_text(json.dumps(values_schema, indent=2) + '\n')
    catalog = chart.parent.parent / 'catalog'
    catalog.mkdir(exist_ok=True)
    (catalog / 'hoover.yaml').write_text(yaml.safe_dump(definition(values_schema), sort_keys=False, width=1000))
    print(json.dumps({'objects': count, 'datasets': sorted(datasets), 'chart': str(chart)}))


if __name__ == '__main__':
    if len(sys.argv) != 4:
        raise SystemExit(__doc__)
    main(*sys.argv[1:])
