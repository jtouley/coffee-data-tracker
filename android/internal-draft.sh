#!/usr/bin/env bash
# Google Play Edits API. Only edit the internal track and leave the release in draft.
set -euo pipefail
: "${PLAY_TOKEN:?Missing Play token}" "${CODE:?Missing version code}"
[[ "$CODE" =~ ^[1-9][0-9]{0,9}$ ]] || exit 1
host=https://androidpublisher.googleapis.com
base=androidpublisher/v3/applications/coffee.registry.app/edits
api() {
  curl --silent --show-error --fail-with-body --max-time 120 \
    -H "Authorization: Bearer $PLAY_TOKEN" "$@"
}
id=$(api -X POST --json '{}' "$host/$base" | jq -er '.id')
[[ "$id" =~ ^[a-zA-Z0-9_-]+$ ]] || exit 1
edit="$host/$base/$id"
trap 'api -X DELETE "$edit" >/dev/null || true' EXIT
track="$edit/tracks/internal"
# Do not overwrite another pending draft.
existing=$(api "$track")
jq -e 'all(.releases[]?; .status == "completed")' <<< "$existing" >/dev/null
uploaded=$(api -H 'Content-Type: application/octet-stream' --data-binary @registry-upload.aab \
  "$host/upload/$base/$id/bundles?uploadType=media")
jq -e --arg code "$CODE" '(.versionCode | tostring) == $code' <<< "$uploaded" >/dev/null
release=$(jq -n --arg code "$CODE" --rawfile notes android/play/en-US/changelogs/default.txt \
  '{status:"draft", versionCodes:[$code], releaseNotes:[{language:"en-US",text:$notes}]}')
body=$(jq --argjson release "$release" '.releases += [$release]' <<< "$existing")
api -X PUT --json "$body" "$track"
api -X POST "$edit:validate"
api -X POST "$edit:commit"
trap - EXIT
