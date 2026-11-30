#!/usr/bin/env python3
"""Write the chart of the Cozystack application OpenDesk from the pinned openDesk release.

Usage: opendesk_chart.py <openDesk src folder> <tools folder> <chart folder> [<work folder>]

The tools folder holds helm and helmfile, as k3s/private/<site>/bin/opendesk does. The tool runs without a cluster:
  1. It writes the zone values of a scratch zone (zone_values()). The zone domain, the master password, the
     Administrator password and the storage class are sentinel strings.
  2. helmfile build gives the release list with the chart source, version, timeout and dependencies of each release.
     helmfile write-values gives the values of each release.
  3. Each master password expression of the openDesk value templates is evaluated with the sentinel master password.
     The values of each release become a template file of the chart: each derived secret becomes its expression,
     and each sentinel becomes the value of the zone. The chart derives the same secrets that helmfile derives.
  4. The tool writes one Flux HelmRelease for each retained release (applications.py RELEASES), with dependsOn in the
     order of the waves (zone.py OPENDESK_WAVES), and one OCIRepository for each chart. It writes releases.json with
     the same list, and ../catalog/opendesk.yaml, the ApplicationDefinition of the kind OpenDesk.

The values of each release have a static part and a zone part. The static part holds no secret and no zone value,
for example the theme images of 690 KiB. It is the ConfigMap opendesk-static-<release> of ../charts/opendesk-static,
which an OCI artifact and a Flux Kustomization apply, so the Helm release of the chart stays below the 1 MiB limit of
its storage Secret. Push that folder with flux push artifact under the chart version.
The chart has these parts:
  - The zone Secret opendesk-zone holds the master password, the Administrator password, the test.user password and
    the client secret of Hoover. A new zone gets random values. An existing zone keeps them (lookup).
  - Each retained release is a HelmRelease of the upstream chart. Its values are the static ConfigMap with the Secret
    opendesk-values-<release> merged over it.
  - Three setup releases of this same chart (value setup.phase) run the steps that k3s/zones/zone-login-no-mfa.sh and
    zone-users.py run on the k3s site: the login flow before the Keycloak bootstrap, and the group mapper, the
    application flags of Administrator and test.user after it. A third setup release checks the Collabora discovery
    of Nextcloud, as zone-patches.py does. Their Jobs are opendesk-templates/_setup.tpl.
The rules of k3s/zones/postrender.py are not part of the chart: they set gVisor and Kata runtimes, TopoLVM block
volumes, priority classes and the CPU policy of the k3s site, which a Cozystack site does not have. The requests are
40 % of the openDesk defaults, as on the k3s site.
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
sys.path.insert(0, str(REPO / 'k3s' / 'zones'))
import applications  # noqa: E402

VERSION = '0.1.8'
DOMAIN = 'zonedomain.invalid'
MASTER = 'sentinelmasterpassword0000'
ADMIN = 'sentinelAdministratorPassword0'
STORAGE_CLASS = 'sentinel-storage-class'
INGRESS_CLASS = 'sentinel-ingress-class'
NAMESPACE = 'sentinelnamespace'
CLUSTER_DOMAIN = 'sentinelclusterdomain.invalid'
HOOVER_SECRET = 'opendesk-hoover-oidc'
# The waves of k3s/zones/zone.py OPENDESK_WAVES, with the retained releases only. A release depends on every release of
# the previous wave and on its needs in its own wave.
WAVES = (
    ('opendesk-migrations-pre',),
    ('opendesk-services', 'services-external'),
    ('nubus',),
    ('open-xchange', 'nextcloud', 'collabora', 'cryptpad', 'jitsi', 'element', 'neoboard', 'openproject', 'xwiki', 'notes'),
    ('opendesk-openproject-bootstrap',),
    ('opendesk-migrations-post',),
)
SETUP_PRE, SETUP_POST, SETUP_OFFICE = 'opendesk-setup-login', 'opendesk-setup-users', 'opendesk-setup-office'
# The image of the office setup Job, which runs kubectl exec in the Nextcloud container.
KUBECTL_IMAGE = 'docker.io/rancher/kubectl:v1.36.2'
EXPRESSION = re.compile(r'\{\{-?\s*(.*?(?:\$masterPassword|env "MASTER_PASSWORD").*?)\s*-?\}\}')


def reduced_resources(source):
    """The requests at 40 % of the openDesk defaults, at most 50m CPU, as k3s/zones/zones.py reduced_resources()."""
    def mebibytes(value):
        number, unit = re.fullmatch(r'([\d.]+)([KMG]i?|)', str(value)).groups()
        return float(number) * {'Ki': 1 / 1024, 'Mi': 1, 'Gi': 1024, 'K': 1 / 1048.576, 'M': 1 / 1.048576, 'G': 953.674, '': 1 / 1048576}[unit]

    def cores(value):
        text = str(value)
        return float(text[:-1]) / 1000 if text.endswith('m') else float(text)
    result = {}
    for name, spec in yaml.safe_load(source.read_text())['resources'].items():
        requests = spec.get('requests') or {}
        if not requests:
            continue
        memory = max(32, int(mebibytes(requests['memory']) * 0.4)) if 'memory' in requests else None
        result[name] = {'requests': {'cpu': f"{int(min(cores(requests.get('cpu', 0.05)), 0.05) * 1000)}m",
                                     **({'memory': f'{memory}Mi'} if memory else {})}}
    return result


def hoover_client(host, portal):
    """The Keycloak client of the Hoover sign-in proxy and its scope, as k3s/zones/zones.py hoover_oidc()."""
    def attribute(name, attr):
        return {'name': name, 'protocol': 'openid-connect', 'protocolMapper': 'oidc-usermodel-attribute-mapper', 'consentRequired': False,
                'config': {'userinfo.token.claim': 'true', 'user.attribute': attr, 'id.token.claim': 'true',
                           'access.token.claim': 'true', 'claim.name': name, 'jsonType.label': 'String'}}
    scope = {'name': 'opendesk-hoover-scope', 'description': 'Claims for the Hoover proxy.', 'protocol': 'openid-connect',
             'protocolMappers': [
                 attribute('opendesk_username', 'uid'), attribute('email', 'mailPrimaryAddress'),
                 attribute('given_name', 'firstname'), attribute('family_name', 'lastname'),
                 {'name': 'groups', 'protocol': 'openid-connect', 'protocolMapper': 'oidc-group-membership-mapper', 'consentRequired': False,
                  'config': {'full.path': 'false', 'id.token.claim': 'true', 'access.token.claim': 'true',
                             'userinfo.token.claim': 'true', 'claim.name': 'groups'}},
                 # Keycloak puts the nonce only in the first ID token, and the proxy compares it after each refresh.
                 {'name': 'nonce', 'protocol': 'openid-connect', 'protocolMapper': 'oidc-nonce-backwards-compatible-mapper',
                  'consentRequired': False, 'config': {}}]}
    client = {'name': 'opendesk-hoover', 'clientId': 'opendesk-hoover', 'protocol': 'openid-connect',
              'clientAuthenticatorType': 'client-secret',
              'secret': {'existingSecret': {'name': HOOVER_SECRET, 'key': 'client-secret'}},
              'redirectUris': [f'https://{host}/oauth2/callback'], 'standardFlowEnabled': True, 'implicitFlowEnabled': False,
              'directAccessGrantsEnabled': False, 'publicClient': False, 'consentRequired': False, 'frontchannelLogout': True,
              'attributes': {'post.logout.redirect.uris': f'https://{host}/*##https://{portal}/*',
                             'frontchannel.logout.url': f'https://{host}/oauth2/sign_out',
                             'frontchannel.logout.session.required': 'false', 'access.token.lifespan': '60'},
              'defaultClientScopes': ['opendesk-hoover-scope']}
    return {'clientScopes': {'opendesk-hoover-scope': scope}, 'clients': {'opendesk-hoover': client}}


def hoover_portal_entry(host):
    """The portal tile of Hoover, as k3s/zones/zones.py hoover_portal() without the icon."""
    base = 'dc=swp-ldap,dc=internal'
    return ('---\naction: "create_or_modify"\nmodule: "portals/entry"\n'
            f'position: "cn=entry,cn=portals,cn=univention,{base}"\nproperties:\n  name: "hoover"\n'
            '  displayName:\n    en_US: "Hoover"\n    de_DE: "Hoover"\n  description:\n'
            '    en_US: "Search documents in this zone."\n    de_DE: "Dokumente in dieser Zone suchen."\n'
            f'  link:\n    - - "en_US"\n      - "https://{host}"\n  linkTarget: "newwindow"\n  activated: true\n'
            f'  anonymous: false\n  allowedGroups:\n    - "cn=Domain Users,cn=groups,{base}"\n...\n---\n'
            'action: "ensure_list_contains"\nmodule: "portals/category"\n'
            f'position: "cn=od.applications,cn=category,cn=portals,cn=univention,{base}"\nproperties:\n'
            f'  entries:\n    - "cn=hoover,cn=entry,cn=portals,cn=univention,{base}"\n...\n')


def zone_values(src, work):
    """The openDesk values of the scratch zone, and the customization files that they name."""
    files = {
        'two-factor-off.yaml': {'nubusKeycloakBootstrap': {'bootstrap': {'twoFactorAuthentication': {'enabled': False}}}},
        'nats-sync.yaml': {'nubusProvisioning': {'nats': {'config': {'jetstream': {'fileStore': {'sync_interval': '1s'}}}}}},
        'xwiki-title.yaml': {'properties': {
            'property:xwiki:XWiki.XWikiPreferences^XWiki.XWikiPreferences.title': 'Knowledge - $!tdoc.displayTitle - openDesk'}},
        'intercom.yaml': {'ics': {'originRegex': '(^|//)[a-z0-9-]+' + ('.' + DOMAIN).replace('.', '\\.') + '$'}},
    }
    for name, value in files.items():
        (work / name).write_text(yaml.safe_dump(value, sort_keys=False))
    hoover, portal = f'hoover.{DOMAIN}', f'portal.{DOMAIN}'
    return {
        'global': {'domain': DOMAIN, 'mailDomain': DOMAIN, 'matrixDomain': DOMAIN},
        'apps': {name: {'enabled': enabled} for name, enabled in applications.OPENDESK_APPS.items()},
        'antivirus': {'icap': {'host': None}, 'milter': {'host': None}},
        'certificate': {'create': False},
        # The tenant ingress has the wildcard certificate of the site as its default certificate.
        'ingress': {'controller': 'nginx', 'ingressClassName': INGRESS_CLASS, 'tls': {'enabled': True, 'secretName': ''}},
        'trust': {'create': True},
        'cluster': {'networking': {'ipFamilies': 'IPv4', 'domain': CLUSTER_DOMAIN}, 'service': {'type': 'ClusterIP'}},
        'persistence': {'storageClassNames': {'RWO': STORAGE_CLASS}},
        'resources': reduced_resources(src / 'helmfile/environments/default/resources.yaml.gotmpl'),
        'deployment': {'timeouts': {'releases': {'opendeskNextcloudManagement': 1200, 'xwiki': 1200}}},
        'functional': {'authentication': {'twoFactor': {'groups': []}, 'newDeviceLoginNotification': {'enabled': False},
                                          'oidc': hoover_client(hoover, portal)},
                       'portal': {'custom': {'extraDataFiles': {'90-hoover-portal.yaml': hoover_portal_entry(hoover)}}},
                       'admin': {'portal': {'deploymentTimestamp': {'enabled': False}}},
                       'internationalization': {'defaultLanguage': 'en_GB'}},
        'customization': {'release': {'ums': [str(work / 'two-factor-off.yaml'), str(work / 'nats-sync.yaml')],
                                      'xwiki': [str(work / 'xwiki-title.yaml')],
                                      'intercomService': [str(work / 'intercom.yaml')]}},
        # The Administrator password of openDesk is a SHA-1 hex value, which the Nubus password check often refuses.
        'secrets': {'nubus': {'systemAccounts': {'administratorPassword': {'value': ADMIN}}}},
    }


def helmfile(src, tools, work, command, *args):
    env = dict(os.environ, PATH=f"{tools}:{os.environ['PATH']}", PWD=str(src), HELM_PLUGINS=str(tools / 'plugins'),
               HELM_CONFIG_HOME=str(work / 'helm-config'), HELM_CACHE_HOME=str(work / 'helm-cache'),
               HELM_DATA_HOME=str(tools / 'data'), HELMFILE_CACHE_HOME=str(work / 'charts'),
               MASTER_PASSWORD=MASTER, DOMAIN=DOMAIN, MAIL_DOMAIN=DOMAIN, MATRIX_DOMAIN=DOMAIN)
    out = subprocess.run(['helmfile', command, '-e', 'dev', '-n', NAMESPACE, '--state-values-file', str(work / 'values.yaml'), *args],
                         cwd=src, env=env, capture_output=True, text=True)
    if out.returncode:
        raise SystemExit(f'helmfile {command} failed: {out.stderr[-2000:]}')
    return out.stdout


def retained():
    return {name for entry in applications.RELEASES.values() for name, kind in entry.items() if kind == 'retained'}


def releases(build):
    """{release: {chart, version, url, timeout, needs, entry}} of the installed retained releases."""
    keep, found = retained(), {}
    for doc in yaml.safe_load_all(build):
        if not doc or 'releases' not in doc:
            continue
        entry = Path(doc['filepath']).parent.name if '/' in doc.get('filepath', '') else None
        repos = {r['name']: r for r in doc.get('repositories') or []}
        for r in doc['releases']:
            if not r.get('installed', True) or r['name'] not in keep:
                continue
            repo, chart = r['chart'].split('/', 1)
            found[r['name']] = {'chart': chart, 'version': str(r['version']), 'url': 'oci://' + repos[repo]['url'] + '/' + chart,
                                'timeout': int(r.get('timeout') or 300), 'needs': [n.split('/')[-1] for n in r.get('needs') or []],
                                'waitForJobs': bool(r.get('waitForJobs'))}
    return found


def entry_of_releases(src):
    """{release: entry} from the release names of each sub-helmfile, as k3s/zones/zone.py entry_releases()."""
    pattern = re.compile(r'^  - name: "?([^"\n{}]+)"?\s*$', re.M)
    out = {}
    for folder in sorted((src / 'helmfile/apps').iterdir()):
        for path in sorted(folder.glob('helmfile*.gotmpl')):
            text = path.read_text()
            if '\nreleases:' in text:
                for name in pattern.findall(text.split('\nreleases:', 1)[1]):
                    out.setdefault(name, folder.name)
    return out


def expressions(src):
    """The master password expressions of the value templates, without their final quote, with the master password as
    .zone.master."""
    found = set()
    for path in (src / 'helmfile').rglob('*.gotmpl'):
        for expr in EXPRESSION.findall(path.read_text()):
            if ':=' in expr:
                # A variable that holds a derived value, for example $redisDefaultPassword of cache.yaml.gotmpl.
                expr = expr.split(':=', 1)[1]
                if 'required' in expr:
                    continue
            expr = re.sub(r'^\((.*)\)$', r'\1', expr.strip())
            expr = re.sub(r'\s*\|\s*quote$', '', expr)
            expr = expr.replace('(env "MASTER_PASSWORD" | default "opendesk")', '$.zone.master').replace('(env "MASTER_PASSWORD")', '$.zone.master')
            expr = expr.replace('$masterPassword', '$.zone.master')
            found.add(expr)
    return sorted(found)


def evaluate(tools, work, exprs):
    """{literal: expression} of each expression with the sentinel master password."""
    chart = work / 'eval'
    (chart / 'templates').mkdir(parents=True, exist_ok=True)
    (chart / 'Chart.yaml').write_text('apiVersion: v2\nname: eval\nversion: 0.0.0\n')
    body = '{{- $ := dict "zone" (dict "master" .Values.master) }}\n' + ''.join(
        f'e{i}: {{{{ {e} | quote }}}}\n' for i, e in enumerate(exprs))
    (chart / 'templates/cm.yaml').write_text('apiVersion: v1\nkind: ConfigMap\nmetadata: {name: e}\ndata:\n' +
                                             ''.join('  ' + line + '\n' for line in body.splitlines()))
    out = subprocess.run([str(tools / 'helm'), 'template', 'e', str(chart), '--set', f'master={MASTER}'],
                         capture_output=True, text=True, check=True).stdout
    data = yaml.safe_load(out)['data']
    return {data[f'e{i}']: e for i, e in enumerate(exprs)}


def go_json(value):
    """The text of the Go template function toJson for a value of strings, lists and maps."""
    text = json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False)
    return text.replace('<', '\\u003c').replace('>', '\\u003e').replace('&', '\\u0026')


def seaweedfs_checksum(rendered, secrets):
    """{checksum: expression} of the annotation checksum/s3-config of values-seaweedfs.yaml.gotmpl. The annotation is
    the SHA-256 of the admin key and the identities of the object stores, so the expression builds the same JSON."""
    identities = []
    for name in sorted(rendered['objectstores']):
        store = rendered['objectstores'][name]
        if store.get('enterprise'):
            continue
        identities.append({'name': name, 'credentials': [{'accessKey': store['username'], 'secretKey': store['secretKey']['value']}],
                           'actions': [f"{a}:{store['bucket']}" for a in store.get('actions') or []]})
    text = go_json({'admin': {'accessKey': 'admin', 'secretKey': rendered['secrets']['minio']['rootPassword']['value']},
                    'identities': identities})
    parts = re.split('(' + '|'.join(sorted(map(re.escape, secrets), key=len, reverse=True)) + ')', text)
    args = ' '.join(f'({secrets[p]})' if p in secrets else json.dumps(p) for p in parts if p)
    return {hashlib.sha256(text.encode()).hexdigest(): f'print {args} | sha256sum'}


def template_values(text, secrets):
    """The values text of one release as a template of the chart. tpl evaluates it with .zone (values_secret())."""
    # The Helm template engine removes the text <no value> from its output, so the template writes its YAML escape.
    text = re.sub(r'(:\s)<no value>$', r'\1"\\u003cno value>"', text, flags=re.M)
    text = text.replace('{{', '\0OPEN\0').replace('}}', '\0CLOSE\0')
    text = text.replace('\0OPEN\0', '{{ "{{" }}').replace('\0CLOSE\0', '{{ "}}" }}')
    # Longer literals first, because a prefixed value holds a shorter literal.
    for literal in sorted(secrets, key=len, reverse=True):
        text = text.replace(literal, '{{ ' + secrets[literal] + ' }}')
    text = text.replace(ADMIN, '{{ $.zone.administrator }}')
    text = text.replace(DOMAIN.replace('.', '\\\\.'), '{{ $.zone.domain | replace "." "\\\\\\\\." }}')
    text = text.replace(DOMAIN.replace('.', '\\.'), '{{ $.zone.domain | replace "." "\\\\." }}')
    text = text.replace(DOMAIN, '{{ $.zone.domain }}')
    text = text.replace(STORAGE_CLASS, '{{ $.zone.storageClass }}').replace(INGRESS_CLASS, '{{ $.zone.ingressClass }}')
    text = text.replace(NAMESPACE, '{{ $.zone.namespace }}').replace(CLUSTER_DOMAIN, '{{ $.zone.clusterDomain }}')
    return text


ABSENT = object()


def split(node, markers):
    """(static, zone) parts of a values tree, with ABSENT for an empty part. A list or a scalar that holds a marker
    belongs to the zone part, because Flux replaces a list when it merges values. Flux merges the static part first
    and the zone part over it. A null value stays, because it removes the default of the chart."""
    if isinstance(node, dict) and node:
        static, zone = {}, {}
        for key, value in node.items():
            a, b = split(value, markers)
            if a is not ABSENT:
                static[key] = a
            if b is not ABSENT:
                zone[key] = b
        return (static if static else ABSENT), (zone if zone else ABSENT)
    text = json.dumps(node)
    return (ABSENT, node) if any(m in text for m in markers) else (node, ABSENT)


def dump(tree):
    return yaml.safe_dump({} if tree is ABSENT else tree, sort_keys=False, width=10 ** 9, allow_unicode=True)


def object_name(release):
    """The name of the Flux objects of a release: the release name with the prefix opendesk- once."""
    return release if release.startswith('opendesk-') else f'opendesk-{release}'


def depends(name, info, entry_of):
    wave_of = {e: i for i, wave in enumerate(WAVES) for e in wave}
    wave = wave_of[entry_of[name]]
    earlier = [w for w in range(wave) if any(wave_of[entry_of[n]] == w for n in info)]
    previous = [n for n in info if earlier and wave_of[entry_of[n]] == earlier[-1]]
    deps = previous + [n for n in info[name]['needs'] if n in info]
    if name == 'opendesk-keycloak-bootstrap':
        deps.append(SETUP_PRE)
    if wave > wave_of['nubus'] and previous and entry_of[previous[0]] == 'nubus':
        deps.append(SETUP_POST)
    return sorted(set(deps))


VALUES_TEMPLATE = '''{{- /* Generated by cozystack/tools/opendesk_chart.py. Do not edit. */}}
{{- if not .Values.setup.phase }}
{{- $zone := include "opendesk.zone" . | fromYaml }}
{{- range $name, $_ := .Files.Glob "files/values/*.yaml" }}
---
apiVersion: v1
kind: Secret
metadata:
  name: opendesk-values-{{ base $name | trimSuffix ".yaml" }}
type: Opaque
stringData:
  values.yaml: |
{{ tpl ($.Files.Get $name) (dict "zone" $zone "Template" $.Template) | indent 4 }}
{{- end }}
{{- end }}
'''

HELPERS = '''{{- /* Generated by cozystack/tools/opendesk_chart.py. Do not edit. */}}
{{- /* The zone values that the value templates read as .zone. The secrets come from the Secret opendesk-zone. */}}
{{- define "opendesk.secrets" -}}
{{- /* One render draws the random values once and keeps them in .Values, so every include reads the same values. */}}
{{- if not (hasKey .Values "generatedZoneSecrets") }}
{{- $old := (lookup "v1" "Secret" .Release.Namespace "opendesk-zone").data | default dict }}
{{- $letters := randAlpha 20 }}
{{- $digits := randNumeric 20 }}
{{- $admin := "Zq" }}
{{- range $i := until 20 }}{{ $admin = printf "%s%s%s" $admin (substr $i (add1 $i | int) $digits) (substr $i (add1 $i | int) $letters) }}{{ end }}
{{- $_ := set .Values "generatedZoneSecrets" (dict
  "master" (get $old "master" | default (randAlphaNum 48 | b64enc))
  "administrator" (get $old "administrator" | default ($admin | b64enc))
  "test-user" (get $old "test-user" | default (printf "Tu7%s" (randAlphaNum 20) | b64enc))
  "hoover-client" (get $old "hoover-client" | default (randAlphaNum 48 | b64enc))) }}
{{- end }}
{{- toYaml .Values.generatedZoneSecrets }}
{{- end }}
{{- define "opendesk.zone" -}}
{{- $s := include "opendesk.secrets" . | fromYaml }}
master: {{ get $s "master" | b64dec | quote }}
administrator: {{ get $s "administrator" | b64dec | quote }}
domain: {{ required "domain is required" .Values.domain | quote }}
storageClass: {{ .Values.storageClass | quote }}
ingressClass: {{ .Values.ingress.className | quote }}
namespace: {{ .Release.Namespace | quote }}
clusterDomain: {{ .Values.clusterDomain | quote }}
{{- end }}
'''

ZONE_TEMPLATE = '''{{- /* Generated by cozystack/tools/opendesk_chart.py. Do not edit. */}}
{{- if not .Values.setup.phase }}
{{- $s := include "opendesk.secrets" . | fromYaml }}
# The secrets of the zone. A random value keeps the value of the Secret that already exists.
apiVersion: v1
kind: Secret
metadata:
  name: opendesk-zone
  annotations:
    helm.sh/resource-policy: keep
type: Opaque
data:
  master: {{ get $s "master" }}
  administrator: {{ get $s "administrator" }}
  test-user: {{ get $s "test-user" }}
  hoover-client: {{ get $s "hoover-client" }}
---
# The pods of the application reach the Kubernetes API, as the openDesk jobs and Nubus require. Their RBAC Roles limit
# what they do there. Cozystack labels every pod of the application with its kind and name.
apiVersion: cilium.io/v2
kind: CiliumNetworkPolicy
metadata:
  name: opendesk-allow-to-apiserver
spec:
  endpointSelector:
    matchLabels:
      apps.cozystack.io/application.kind: OpenDesk
      apps.cozystack.io/application.name: {{ .Release.Name | trimPrefix "opendesk-" }}
  egress:
    - toEntities: [kube-apiserver]
---
# The Keycloak bootstrap and the sign-in proxy of the Hoover application read this client secret.
apiVersion: v1
kind: Secret
metadata:
  name: ''' + HOOVER_SECRET + '''
type: Opaque
data:
  client-secret: {{ get $s "hoover-client" }}
{{- end }}
'''


def releases_template(info, entry_of):
    out = ['{{- /* Generated by cozystack/tools/opendesk_chart.py. Do not edit. */}}', '{{- if not .Values.setup.phase }}',
           # Flux installs each release under its release name. A HelmRelease of another application with that name,
           # such as the SeaweedFS of a tenant, would be upgraded with the openDesk chart.
           '{{- range $name := list ' + ' '.join(f'"{n}"' for n in sorted(info)) + ' }}',
           '{{- $other := lookup "helm.toolkit.fluxcd.io/v2" "HelmRelease" $.Release.Namespace $name }}',
           '{{- if and $other (ne (dig "metadata" "labels" "app.kubernetes.io/part-of" "" $other) "opendesk") }}',
           '{{- fail (printf "The HelmRelease %s of another application uses the name of an openDesk release. Remove that application from the tenant first, for example the SeaweedFS of the tenant." $name) }}',
           '{{- end }}', '{{- end }}']
    out.append('''---
# The static values of the releases: ConfigMaps from an OCI artifact, outside the Helm release of this chart.
apiVersion: source.toolkit.fluxcd.io/v1
kind: OCIRepository
metadata:
  name: opendesk-static
spec:
  interval: 1h
  url: {{ required "static.url is required" .Values.static.url }}
  ref:
    # Flux adds the digest to the chart version (0.1.1+<digest>), and the artifact has the plain version.
    tag: {{ .Values.static.tag | default (.Chart.Version | splitList "+" | first) | quote }}
---
apiVersion: kustomize.toolkit.fluxcd.io/v1
kind: Kustomization
metadata:
  name: opendesk-static
spec:
  interval: 1h
  sourceRef:
    kind: OCIRepository
    name: opendesk-static
  path: ./
  prune: true
  wait: true
  targetNamespace: {{ .Release.Namespace }}''')
    for name in sorted(info):
        r = info[name]
        out.append(f'''---
apiVersion: source.toolkit.fluxcd.io/v1
kind: OCIRepository
metadata:
  name: {object_name(name)}
spec:
  interval: 24h
  url: {r['url']}
  ref:
    tag: "{r['version']}"
  layerSelector:
    mediaType: application/vnd.cncf.helm.chart.content.v1.tar+gzip
    operation: copy''')
    for name in sorted(info):
        r = info[name]
        deps = ''.join(f'\n    - name: {object_name(d)}' for d in depends(name, info, entry_of))
        out.append(f'''---
apiVersion: helm.toolkit.fluxcd.io/v2
kind: HelmRelease
metadata:
  name: {object_name(name)}
  labels:
    app.kubernetes.io/part-of: opendesk
    sharding.fluxcd.io/key: tenants
spec:
  releaseName: {name}
  interval: 1h
  timeout: {max(r['timeout'], 600)}s
  chartRef:
    kind: OCIRepository
    name: {object_name(name)}
  # helm-controller stops an install early when a pod restarts, which Nubus pods do until LDAP runs. An uninstall
  # remediation would start the release again from the beginning, so a failed action is retried without it. Nubus
  # names some Jobs by the release revision, and each retry replaces a running Job, so the retries are 15 minutes apart.
  install:
    strategy:
      name: RetryOnFailure
      retryInterval: 15m
  upgrade:
    strategy:
      name: RetryOnFailure
      retryInterval: 15m
  valuesFrom:
    - kind: ConfigMap
      name: opendesk-static-{name}
      valuesKey: values.yaml
    - kind: Secret
      name: opendesk-values-{name}
      valuesKey: values.yaml''' + (f'\n  dependsOn:{deps}' if deps else ''))
    for phase, name, deps in (('login', SETUP_PRE, ['ums']), ('users', SETUP_POST, ['opendesk-keycloak-bootstrap']),
                              ('office', SETUP_OFFICE, ['opendesk-nextcloud', 'collabora-online'])):
        out.append(f'''---
apiVersion: helm.toolkit.fluxcd.io/v2
kind: HelmRelease
metadata:
  name: {name}
  labels:
    app.kubernetes.io/part-of: opendesk
    sharding.fluxcd.io/key: tenants
spec:
  releaseName: {name}
  interval: 1h
  timeout: 1800s
  chartRef: {{{{ toJson .Values.setup.chartRef }}}}
  # helm-controller stops an install early when a pod restarts, which Nubus pods do until LDAP runs. An uninstall
  # remediation would start the release again from the beginning, so a failed action is retried without it. Nubus
  # names some Jobs by the release revision, and each retry replaces a running Job, so the retries are 15 minutes apart.
  install:
    strategy:
      name: RetryOnFailure
      retryInterval: 15m
  upgrade:
    strategy:
      name: RetryOnFailure
      retryInterval: 15m
  values:
    domain: {{{{ .Values.domain | quote }}}}
    setup:
      phase: {phase}
      images: {{{{ toJson .Values.setup.images }}}}
  dependsOn:''' + ''.join(f'\n    - name: {object_name(d)}' for d in deps))
    out.append('{{- end }}')
    return '\n'.join(out) + '\n'


SCHEMA = {
    '$schema': 'http://json-schema.org/draft-07/schema#', 'type': 'object',
    'properties': {
        'domain': {'type': 'string', 'description': 'The domain of the zone. Each application has a host below it, for example portal.<domain>.'},
        'storageClass': {'type': 'string', 'description': 'The StorageClass of the volumes of the applications.'},
        'clusterDomain': {'type': 'string', 'description': 'The DNS domain of the Services of the cluster.'},
        'ingress': {'type': 'object', 'properties': {'className': {'type': 'string', 'description': 'The IngressClass of the tenant.'}}},
        'static': {'type': 'object', 'properties': {
            'url': {'type': 'string', 'description': 'The OCI artifact of the static values, for example oci://<registry>/<project>/opendesk-static.'},
            'tag': {'type': 'string', 'description': 'The tag of the artifact. Empty uses the chart version.'}}},
        'setup': {'type': 'object', 'description': 'The setup releases of the chart.', 'properties': {
            'phase': {'type': 'string', 'description': 'Empty for the application. login, users and office select the setup Jobs.'},
            'chartRef': {'type': 'object', 'additionalProperties': {'type': 'string'}},
            'images': {'type': 'object', 'additionalProperties': {'type': 'string'}}}},
    },
}


def definition():
    """The ApplicationDefinition of the kind OpenDesk (format of the Cozystack v1.7 catalog). The form has the zone values.
    The setup values keep the defaults of the chart."""
    form = {'type': 'object', 'properties': {
        'domain': {'type': 'string', 'default': '', 'description': SCHEMA['properties']['domain']['description']},
        'storageClass': {'type': 'string', 'default': '', 'description': SCHEMA['properties']['storageClass']['description']},
        'clusterDomain': {'type': 'string', 'default': 'cluster.local', 'description': SCHEMA['properties']['clusterDomain']['description']},
        'ingress': {'type': 'object', 'properties': {'className': {'type': 'string', 'default': 'tenant-root'}}},
        'static': {'type': 'object', 'properties': {
            'url': {'type': 'string', 'default': '', 'description': SCHEMA['properties']['static']['properties']['url']['description']},
            'tag': {'type': 'string', 'default': ''}}}}}
    keys = [['apiVersion'], ['kind'], ['metadata'], ['metadata', 'name']] + [['spec', k] for k in form['properties']]
    return {
        'apiVersion': 'cozystack.io/v1alpha1', 'kind': 'ApplicationDefinition', 'metadata': {'name': 'opendesk'},
        'spec': {
            'application': {'kind': 'OpenDesk', 'singular': 'opendesk', 'plural': 'opendesks',
                            'openAPISchema': json.dumps({'title': 'Chart Values', **form}, separators=(',', ':'))},
            'dashboard': {'category': 'Investigation', 'singular': 'OpenDesk', 'plural': 'OpenDesk',
                          'description': 'Files, documents, wiki and calls of a zone, with its sign-in service',
                          'tags': ['office', 'identity'], 'keysOrder': keys},
            'release': {'chartRef': {'kind': 'OCIRepository', 'name': 'opendesk-chart', 'namespace': 'cozy-system'},
                        'labels': {'sharding.fluxcd.io/key': 'tenants'}, 'prefix': 'opendesk-'},
            'secrets': {'exclude': [], 'include': [{'resourceNames': ['opendesk-zone']}]},
            'services': {'exclude': [], 'include': []},
        },
    }


def image(spec):
    return f"{spec['registry']}/{spec['repository']}:{spec['tag']}"


def main():
    src, tools, chart = Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve(), Path(sys.argv[3]).resolve()
    work = Path(sys.argv[4]).resolve() if len(sys.argv) > 4 else Path(tempfile.mkdtemp(prefix='opendesk-chart-'))
    work.mkdir(parents=True, exist_ok=True)
    (work / 'values.yaml').write_text(yaml.safe_dump(zone_values(src, work), sort_keys=False))
    build = helmfile(src, tools, work, 'build')
    info = releases(build)
    entry_of = entry_of_releases(src)
    missing = retained() - set(info)
    if missing:
        raise SystemExit(f'the build has no installed release {", ".join(sorted(missing))}')
    rendered = next(d for d in yaml.safe_load_all(build) if d and 'renderedvalues' in d)['renderedvalues']
    images = {'keycloak': image(rendered['images']['nubusKeycloak']), 'udm': image(rendered['images']['nubusUdmRestApi'])}
    values_dir = work / 'write-values'
    shutil.rmtree(values_dir, ignore_errors=True)
    helmfile(src, tools, work, 'write-values', '--output-file-template', str(values_dir / '{{ .Release.Name }}.yaml'))
    secrets = evaluate(tools, work, expressions(src))
    secrets.update(seaweedfs_checksum(rendered, secrets))
    if os.path.exists(chart):
        shutil.rmtree(chart)
    (chart / 'templates').mkdir(parents=True)
    (chart / 'files/values').mkdir(parents=True)
    static_dir = chart.parent / 'opendesk-static'
    if static_dir.exists():
        shutil.rmtree(static_dir)
    static_dir.mkdir()
    markers = list(secrets) + ['zonedomain', ADMIN, STORAGE_CLASS, INGRESS_CLASS, NAMESPACE, CLUSTER_DOMAIN]
    for name in sorted(info):
        static, zone = split(yaml.safe_load((values_dir / f'{name}.yaml').read_text()), markers)
        (chart / 'files/values' / f'{name}.yaml').write_text(template_values(dump(zone), secrets))
        (static_dir / f'{name}.yaml').write_text(yaml.safe_dump({
            'apiVersion': 'v1', 'kind': 'ConfigMap', 'metadata': {'name': f'opendesk-static-{name}'},
            'data': {'values.yaml': dump(static)}}, sort_keys=False, width=10 ** 9, allow_unicode=True))
    (static_dir / 'kustomization.yaml').write_text(yaml.safe_dump({
        'apiVersion': 'kustomize.config.k8s.io/v1beta1', 'kind': 'Kustomization',
        'resources': [f'{n}.yaml' for n in sorted(info)]}, sort_keys=False))
    (chart / 'Chart.yaml').write_text(yaml.safe_dump({
        'apiVersion': 'v2', 'name': 'opendesk', 'version': VERSION, 'appVersion': src.parent.name.removeprefix('opendesk-v'),
        'description': 'openDesk of one zone: Nubus, Nextcloud, Collabora, XWiki and Jitsi as Flux HelmReleases.'}, sort_keys=False))
    (chart / 'values.yaml').write_text(
        '# The domain of the zone. Each application has a host below it, for example portal.<domain>.\n'
        'domain: ""\n'
        '# The DNS domain of the Services of the cluster (cluster-domain of k3s).\n'
        'clusterDomain: cluster.local\n'
        '# The StorageClass of the volumes of the applications. Empty uses the default class.\n'
        'storageClass: ""\n'
        'ingress:\n  className: tenant-root\n'
        '# The OCI artifact of the static values (../opendesk-static). The tag defaults to the chart version.\n'
        'static:\n  url: ""\n  tag: ""\n'
        '# The setup releases use this chart with a phase.\n'
        'setup:\n  phase: ""\n  chartRef: {kind: OCIRepository, name: opendesk-chart, namespace: cozy-system}\n'
        f"  images:\n    keycloak: {images['keycloak']}\n    udm: {images['udm']}\n    kubectl: {KUBECTL_IMAGE}\n")
    (chart / 'values.schema.json').write_text(json.dumps(SCHEMA, indent=1) + '\n')
    (chart / 'templates/_helpers.tpl').write_text(HELPERS)
    (chart / 'templates/values.yaml').write_text(VALUES_TEMPLATE)
    (chart / 'templates/zone.yaml').write_text(ZONE_TEMPLATE)
    (chart / 'templates/releases.yaml').write_text(releases_template(info, entry_of))
    shutil.copy(HERE / 'opendesk-templates/_setup.tpl', chart / 'templates/_setup.tpl')
    (chart / 'templates/setup.yaml').write_text('{{- if .Values.setup.phase }}{{ include "opendesk.setup" . }}{{- end }}\n')
    catalog = chart.parent.parent / 'catalog'
    catalog.mkdir(exist_ok=True)
    (catalog / 'opendesk.yaml').write_text(yaml.safe_dump(definition(), sort_keys=False, width=1000))
    (chart / 'releases.json').write_text(json.dumps({n: {**info[n], 'dependsOn': depends(n, info, entry_of)} for n in sorted(info)}, indent=1) + '\n')
    print(json.dumps({'chart': str(chart), 'releases': len(info), 'secrets': len(secrets), 'work': str(work)}))


if __name__ == '__main__':
    main()
