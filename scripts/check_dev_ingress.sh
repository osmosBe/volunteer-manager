#!/usr/bin/env bash
# Read effective Azure settings using the existing deployment identity.
set -euo pipefail

app=(--name "${CONTAINER_APP_NAME:?}" --resource-group "${RESOURCE_GROUP:?}")
ingress=$(az containerapp show "${app[@]}" --only-show-errors --output json \
  --query 'properties.configuration.ingress.{port:targetPort,insecure:allowInsecure,transport:transport,extra:additionalPortMappings}')
if ! jq -e '(.port == 8000) and (.insecure != true)
    and (.transport == "auto" or .transport == "http" or .transport == "http2")
    and (all(.extra[]?; .external != true))' <<< "$ingress" >/dev/null; then
  echo 'DEV ingress check failed. Review HTTPS, HTTP transport, target port and additional external ports.' >&2
  exit 1
fi
echo 'DEV ingress uses HTTPS and the application HTTP port. No additional external port was found.'

mode=$(az containerapp show "${app[@]}" --only-show-errors --output tsv \
  --query "properties.template.containers[0].env[?name=='AUTH_MODE'].value | [0]")
case "${mode,,}" in
  oidc) echo 'Application uses OIDC. EasyAuth check does not apply.'; exit 0 ;;
  easyauth) ;;
  *) echo 'DEV authentication mode could not be verified.' >&2; exit 1 ;;
esac
resource_id=$(az containerapp show "${app[@]}" --only-show-errors --query id --output tsv)
# Only report booleans. Do not copy identity, token or registration data into logs.
if ! auth=$(az rest --method get \
    --url "${resource_id}/authConfigs/current?api-version=2024-03-01" \
    --query 'properties.{platform:platform.enabled,provider:identityProviders.azureActiveDirectory.enabled,client:identityProviders.azureActiveDirectory.registration.clientId != `null`,issuer:identityProviders.azureActiveDirectory.registration.openIdIssuer != `null`}' \
    --only-show-errors --output json 2>/dev/null); then
  echo '::warning::Effective EasyAuth settings could not be read. An operator must verify the configuration for this deployment.'
  exit 0
fi
if ! jq -e '.platform == true and .provider != false and .client == true and .issuer == true' <<< "$auth" >/dev/null; then
  echo 'Effective EasyAuth configuration lacks an enabled platform or a configured Entra registration.' >&2
  exit 1
fi
echo 'Effective EasyAuth platform and Entra registration are enabled. Verify the intended issuer and audience in the operator review.'
