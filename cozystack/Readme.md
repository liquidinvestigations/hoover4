# Cozystack applications of a zone

This folder holds the trial of a zone on Cozystack. A zone is one Cozystack tenant, which runs the applications
`Hoover` and `OpenDesk` of this folder beside the managed stores of the tenant.

The k3s deployment of [k3s/](../k3s) stays the supported way to install a zone.

## Find the parts

| Path | Purpose |
|---|---|
| [tools/hoover_chart.py](tools/hoover_chart.py) | Writes the chart `charts/hoover` from one render of [k3s/hoover/manifests.py](../k3s/hoover/manifests.py) with the store layout `local`. Its docstring names each value that the chart takes from the zone. |
| [charts/hoover/](charts/hoover) | The generated chart of Hoover with its stores. Do not edit it. Run the tool again. |
| [tools/opendesk_chart.py](tools/opendesk_chart.py) | Writes the chart `charts/opendesk` and the static values `charts/opendesk-static` from the pinned openDesk release. Its docstring names each step. |
| [tools/opendesk-templates/](tools/opendesk-templates) | The setup Jobs that the tool copies into the chart. |
| [charts/opendesk/](charts/opendesk) | The generated chart of openDesk: one Flux `HelmRelease` for each retained openDesk release. Do not edit it. |
| [charts/opendesk-static/](charts/opendesk-static) | The generated ConfigMaps of the static values of each release, for an OCI artifact. Do not edit them. |
| [catalog/](catalog) | The `ApplicationDefinition` objects of `Hoover` and `OpenDesk`. The tools write them. |

## Write the Hoover chart

1. Render an installation with the store layout `local` (`manifests.py <installation> show`) to a JSON file.
2. Run `python3 cozystack/tools/hoover_chart.py <render.json> <zone id> cozystack/charts/hoover`.
3. Run `helm lint cozystack/charts/hoover`.

The chart creates the Secrets `hoover-runtime` and `oauth2-proxy`. A random value keeps the value of the Secret that
already exists. The client secret of the sign-in comes from the Secret that `oidc.clientSecretRef` names.
The identity service of the zone reads the same Secret.

Each pod of the chart has the label `hoover.dev/app=hoover`. The network policies that select pods by the absence of
a label select only these pods, so they do not change other applications of the tenant namespace.

## Write the OpenDesk chart

1. Unpack the openDesk release, and put `helm` and `helmfile` into one folder, as `k3s/zones/zone.py` requires.
2. Run `python3 cozystack/tools/opendesk_chart.py <openDesk src> <tools folder> cozystack/charts/opendesk`.
   The tool needs access to the chart registry of openDesk, and it takes about 5 minutes.
3. Push the chart to the registry of the site.
4. Push `charts/opendesk-static` with `flux push artifact` under the chart version.

Each retained release of `k3s/zones/applications.py` becomes a `HelmRelease` of its upstream chart.
The releases depend on each other in the order of the waves of `k3s/zones/zone.py`.
The values of a release are the values that `helmfile write-values` computes for a zone.
The chart derives the openDesk secrets from the master password in the Secret `opendesk-zone`, as helmfile does.
A new zone gets a random master password. An existing zone keeps it.
The rules of `k3s/zones/postrender.py` are not part of the chart.
Three setup releases of the same chart run Jobs: the login flow before the openDesk Keycloak bootstrap, the
application flags of Administrator and the user `test.user` after it, and the Collabora discovery check of Nextcloud.
The chart stops when a `HelmRelease` of another application has the name of an openDesk release, for example the
SeaweedFS of a tenant. Turn that application off in the tenant first.
Set `clusterDomain` to the `cluster-domain` of the cluster when it is not `cluster.local`.

The chart creates the Secret `opendesk-hoover-oidc` with the client secret of Hoover.
Set `oidc.clientSecretRef.name` of the `Hoover` application to that name.
