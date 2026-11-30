{{- /* Copied by cozystack/tools/opendesk_chart.py. The steps of k3s/zones/zone-login-no-mfa.sh and zone-users.py
       (phases login and users), and the Collabora discovery check of zone-patches.py (phase office).
       Each step checks the state first, so a Job that runs again changes nothing. */}}
{{- define "opendesk.setup" }}
{{- if eq .Values.setup.phase "office" }}
{{- include "opendesk.setup.office" . }}
{{- else }}
{{- $kcadm := `set -eu
kcadm() { /opt/keycloak/bin/kcadm.sh "$@" --config /tmp/kcadm.config; }
until kcadm config credentials --server http://ums-keycloak:8080 --realm master --user kcadmin --password "$KC_PASSWORD" >/dev/null 2>&1; do sleep 5; done
until kcadm get realms/opendesk --fields id >/dev/null 2>&1; do sleep 5; done
` }}
apiVersion: batch/v1
kind: Job
metadata:
  name: opendesk-setup-{{ .Values.setup.phase }}-keycloak
spec:
  backoffLimit: 20
  ttlSecondsAfterFinished: 86400
  template:
    spec:
      restartPolicy: OnFailure
      containers:
        - name: keycloak
          image: {{ .Values.setup.images.keycloak }}
          command: [bash, -c]
          env:
            - name: KC_PASSWORD
              valueFrom: {secretKeyRef: {name: keycloak-admin-password, key: adminPassword}}
          resources: {requests: {cpu: 50m, memory: 256Mi}}
          args:
            - |
{{ $kcadm | indent 14 }}
{{- if eq .Values.setup.phase "login" }}
              # A zone with two-factor login off has no 2fa-browser flow and no "2FA role". The openDesk Keycloak
              # bootstrap reads both, so a copy of the browser flow and an unassigned role stand in for them.
              kcadm get authentication/flows -r opendesk --fields alias | grep -q '"2fa-browser"' || kcadm create authentication/flows/browser/copy -r opendesk -s newName=2fa-browser
              kcadm get roles -r opendesk --fields name | grep -q '"2FA role"' || kcadm create roles -r opendesk -s 'name=2FA role'
              echo login flow ready
{{- else }}
              # The bootstrap leaves out the LDAP group mapper. Without it no user has a group, and Nextcloud and
              # XWiki get no user claims.
              until provider=$(kcadm get components -r opendesk -q type=org.keycloak.storage.UserStorageProvider --fields id | grep '"id"' | head -1 | cut -d'"' -f4) && [ -n "$provider" ]; do sleep 5; done
              if ! kcadm get components -r opendesk -q parent="$provider" --fields name | grep -q '"univention-groups"'; then
                kcadm create components -r opendesk -s name=univention-groups -s providerId=group-ldap-mapper \
                  -s providerType=org.keycloak.storage.ldap.mappers.LDAPStorageMapper -s parentId="$provider" \
                  -s 'config."groups.dn"=["cn=groups,dc=swp-ldap,dc=internal"]' -s 'config."group.name.ldap.attribute"=["cn"]' \
                  -s 'config."group.object.classes"=["univentionGroup"]' -s 'config."preserve.group.inheritance"=["false"]' \
                  -s 'config."ignore.missing.groups"=["false"]' -s 'config."membership.ldap.attribute"=["memberUid"]' \
                  -s 'config."membership.attribute.type"=["UID"]' -s 'config."membership.user.ldap.attribute"=["uid"]' \
                  -s 'config."memberof.ldap.attribute"=["memberOf"]' -s 'config."mode"=["READ_ONLY"]' \
                  -s 'config."user.roles.retrieve.strategy"=["LOAD_GROUPS_BY_MEMBER_ATTRIBUTE"]' -s 'config."groups.path"=["/"]' \
                  -s 'config."drop.non.existing.groups.during.sync"=["false"]'
                mapper=$(kcadm get components -r opendesk -q parent="$provider" -q name=univention-groups --fields id | grep '"id"' | cut -d'"' -f4)
                kcadm create "user-storage/$provider/mappers/$mapper/sync?direction=fedToKeycloak" -r opendesk >/dev/null
              fi
              kcadm update realms/opendesk -s browserFlow=browser
              echo group mapper and login flow ready
---
apiVersion: batch/v1
kind: Job
metadata:
  name: opendesk-setup-users-udm
spec:
  backoffLimit: 20
  ttlSecondsAfterFinished: 86400
  template:
    spec:
      restartPolicy: OnFailure
      containers:
        - name: udm
          image: {{ .Values.setup.images.udm }}
          command: [python3, -c]
          env:
            - name: ADMIN_PASSWORD
              valueFrom: {secretKeyRef: {name: ums-nubus-credentials, key: administrator_password}}
            - name: TEST_USER_PASSWORD
              valueFrom: {secretKeyRef: {name: opendesk-zone, key: test-user}}
            - name: MAIL_DOMAIN
              value: {{ .Values.domain | quote }}
          resources: {requests: {cpu: 50m, memory: 128Mi}}
          args:
            - |
              import base64,json,os,time,urllib.parse,urllib.request,urllib.error
              BASE='dc=swp-ldap,dc=internal'
              AUTH='Basic '+base64.b64encode(('Administrator:'+os.environ['ADMIN_PASSWORD']).encode()).decode()
              def call(method,path,body=None,headers={}):
                  r=urllib.request.Request('http://ums-udm-rest-api:9979/univention/udm/'+path,method=method,
                      data=json.dumps(body).encode() if body is not None else None,
                      headers={'Authorization':AUTH,'Accept':'application/json','Content-Type':'application/json',**headers})
                  with urllib.request.urlopen(r,timeout=60) as a:return dict(a.headers),json.loads(a.read() or b'{}')
              def user(uid):
                  _,found=call('GET','users/user/?filter=uid%3D'+uid+'&properties=%2A')
                  items=found.get('_embedded',{}).get('udm:object',[])
                  return items[0] if items else None
              for _ in range(180):
                  try:
                      user('Administrator');break
                  except (urllib.error.URLError,OSError) as e:
                      print('waiting for the UDM REST API:',e,flush=True);time.sleep(5)
              # The application flags of k3s/zones/zone-users.py: Nextcloud, XWiki and Jitsi.
              ENABLED={'opendesk%sEnabled'%a:True for a in ('Fileshare','Knowledgemanagement','Videoconference')}
              ADMIN={'opendesk%sAdmin'%a:True for a in ('Fileshare','Knowledgemanagement')}
              def ensure(item,wanted):
                  if all(item['properties'].get(k)==v for k,v in wanted.items()):return 'flags on'
                  dn=urllib.parse.quote(item['dn'],safe='')
                  headers,_=call('GET','users/user/'+dn)
                  call('PATCH','users/user/'+dn,{'properties':wanted},{'If-Match':headers.get('Etag','*')})
                  return 'flags set'
              result={'Administrator':ensure(user('Administrator'),{**ENABLED,**ADMIN})}
              found=user('test.user')
              if found is None:
                  call('POST','users/user/',{'position':'cn=users,'+BASE,'properties':{'username':'test.user','firstname':'Test',
                      'lastname':'User','password':os.environ['TEST_USER_PASSWORD'],
                      'mailPrimaryAddress':'test.user@'+os.environ['MAIL_DOMAIN'],**ENABLED}})
                  result['test.user']='created'
              else:result['test.user']=ensure(found,ENABLED)
              print(json.dumps(result))
{{- end }}
{{- end }}
{{- end }}
{{- /* Nextcloud keeps the first Collabora discovery answer without expiry. An answer from before Collabora was ready
       is empty, and each document open then fails with HTTP 500. The Job fetches the discovery again when the stored
       answer is not valid XML, with the stored callback address. */}}
{{- define "opendesk.setup.office" }}
apiVersion: v1
kind: ServiceAccount
metadata:
  name: opendesk-setup-office
---
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: opendesk-setup-office
rules:
  - apiGroups: [apps]
    resources: [deployments, replicasets]
    verbs: [get, list, watch]
  - apiGroups: [""]
    resources: [pods]
    verbs: [get, list]
  - apiGroups: [""]
    resources: [pods/exec]
    verbs: [create]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: opendesk-setup-office
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: Role
  name: opendesk-setup-office
subjects:
  - kind: ServiceAccount
    name: opendesk-setup-office
---
apiVersion: batch/v1
kind: Job
metadata:
  name: opendesk-setup-office-discovery
spec:
  backoffLimit: 20
  ttlSecondsAfterFinished: 86400
  template:
    spec:
      restartPolicy: OnFailure
      serviceAccountName: opendesk-setup-office
      initContainers:
        - name: collabora-ready
          image: {{ .Values.setup.images.kubectl }}
          args: [rollout, status, deployment/collabora, --timeout=900s]
          resources: {requests: {cpu: 10m, memory: 32Mi}}
      containers:
        - name: discovery
          image: {{ .Values.setup.images.kubectl }}
          resources: {requests: {cpu: 10m, memory: 32Mi}}
          args:
            - exec
            - deploy/opendesk-nextcloud-aio
            - -c
            - aio
            - --
            - sh
            - -c
            - |
              set -eu
              valid() {
                php <<'PHP' | tail -n 1
              <?php
              require "/var/www/html/lib/base.php";
              $d = \OCP\Server::get(\OCA\Richdocuments\Service\DiscoveryService::class)->get();
              echo ($d && @simplexml_load_string($d) !== false) ? "valid" : "invalid";
              PHP
              }
              if [ "$(valid)" = valid ]; then echo discovery valid; exit 0; fi
              callback=$(php /var/www/html/occ config:app:get richdocuments wopi_callback_url)
              php /var/www/html/occ richdocuments:activate-config --callback-url="$callback"
              [ "$(valid)" = valid ] && echo discovery fetched again
{{- end }}
