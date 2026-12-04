#!/usr/bin/env bash
set -euo pipefail
BASE=${SPEECHCORE_BASE_URL:-https://speechcore.neuraldeep.ru/api}
HUB=${NEURALDEEP_HUB_URL:-https://api.neuraldeep.ru/v1}
KEY=${NEURALDEEP_SPEECHCORE_API_KEY:-${NEURALDEEP_API_KEY:-}}
CURL=(curl --fail-with-body --silent --show-error --connect-timeout "${CONNECT_TIMEOUT:-30}" --max-time "${HTTP_TIMEOUT:-300}")
usage(){ cat <<'EOF'
Usage:
  client.sh check upload --minutes N
  client.sh run upload --file FILE --minutes N --wallet-limit RUB --state STATE --output OUTPUT
  client.sh resume --job-id ID --state STATE --output OUTPUT [--markdown|--speakers]
  client.sh history [--limit N]
EOF
}
fail(){ echo "blocked: $*" >&2; exit 1; }
need_key(){ [ -n "$KEY" ] || fail "missing NeuralDeep key"; }
json_file(){ [ -s "$1" ] && jq empty "$1" >/dev/null || fail "invalid or empty JSON response"; }
request_json(){ local method=$1 url=$2 out=$3; shift 3; "${CURL[@]}" -X "$method" -H "Authorization: Bearer $KEY" "$@" "$url" -o "$out"; json_file "$out"; }
preflight(){
  local minutes=$1 approval=${2:-} limits prices usage mode rate balance cap estimate
  need_key; [[ "$minutes" =~ ^[1-9][0-9]*$ ]] || fail "minutes must be positive"
  limits=$(mktemp); prices=$(mktemp); usage=$(mktemp); trap 'rm -f "$limits" "$prices" "$usage"' RETURN
  request_json GET "$HUB/limits" "$limits"; mode=$(jq -r '.key.billing_mode // empty' "$limits")
  if [ "$mode" = subscription ]; then
    request_json GET "$BASE/usage" "$usage"
    jq -e '(.used_today|type)=="number" and (.daily_limit|type)=="number" and (.remaining|type)=="number" and .remaining==(.daily_limit-.used_today) and .remaining>=1' "$usage" >/dev/null || fail "invalid or exhausted SpeechCore usage schema"
    echo subscription; return
  fi
  [ "$mode" = wallet ] || fail "unsupported billing mode"
  request_json GET https://neuraldeep.ru/api/public/wallet-prices "$prices"
  rate=$(jq -r '[.prices[]|select(.model=="speechcore" and .billing=="minute")|.rub_per_min][0] // empty' "$prices")
  balance=$(jq -r '.wallet.balance_rub // empty' "$limits"); numfmt='^[0-9]+([.][0-9]+)?$'
  [[ "$rate" =~ $numfmt && "$balance" =~ $numfmt ]] || fail "invalid wallet schema"
  estimate=$(awk -v m="$minutes" -v r="$rate" 'BEGIN{printf "%.2f",m*r}')
  awk -v e="$estimate" -v b="$balance" 'BEGIN{exit !(e<=b)}' || fail "wallet balance is below estimated cost"
  cap=$(jq -c '.key.cap' "$limits")
  if [ "$cap" != null ]; then
    jq -e '.key.cap|type=="object" and (.cap_blocked|type)=="boolean" and (.spend_cap_rub|type)=="number" and (.spent_rub|type)=="number" and (.cap_blocked|not) and (.spend_cap_rub==0 or .spent_rub+'"$estimate"'<=.spend_cap_rub)' "$limits" >/dev/null || fail "wallet spending cap does not cover estimate"
  fi
  [ -n "$approval" ] || { echo "wallet_approval_required: $estimate RUB" >&2; return 2; }
  awk -v a="$approval" -v e="$estimate" 'BEGIN{exit !(a+0>=e)}' || fail "approved wallet limit is below estimate"
  echo wallet
}
state_init(){ local state=$1; [ ! -e "$state" ] || fail "state exists; reconcile before retry"; umask 077; printf '{"status":"reconciliation_required","provider_job_id":null,"errors":[]}
' > "$state"; }
urlencode(){ jq -nr --arg x "$1" '$x|@uri'; }
run_upload(){
  local file= minutes= wallet= state= output mode task status tmp
  local -a options=()
  while [ $# -gt 0 ]; do case $1 in
    --file) file=$2; shift 2;; --minutes) minutes=$2; shift 2;; --wallet-limit) wallet=$2; shift 2;;
    --state) state=$2; shift 2;; --output) output=$2; shift 2;;
    --diarize) options+=(--get 'diarize=true'); shift;;
    --diarize-speakers-num) [[ ${2:-} =~ ^([1-9]|1[0-9]|20)$ ]] || fail 'speaker count must be 1..20'; options+=(--get "diarize_speakers_num=$2"); shift 2;;
    --diarize-max-speakers) [[ ${2:-} =~ ^([1-9]|1[0-9]|20)$ ]] || fail 'speaker limit must be 1..20'; options+=(--get "diarize_max_speakers=$2"); shift 2;;
    --language) options+=(--get "language=$2"); shift 2;;
    --hotwords) [ ${#2} -le 500 ] || fail 'hotwords too long'; options+=(--get "hotwords=$2"); shift 2;;
    --initial-prompt) [ ${#2} -le 2000 ] || fail 'initial prompt too long'; options+=(--get "initial_prompt=$2"); shift 2;;
    *) fail "unknown upload option: $1";;
  esac; done
  [ -f "$file" ] || fail "input file is not a regular file"; [ -n "$state" ] && [ -n "$output" ] || fail "state and output are required"; [ "$state" != "$output" ] || fail "state and output must differ"
  mode=$(preflight "$minutes" "$wallet") || { [ $? -eq 2 ] && exit 2 || exit 1; }; state_init "$state"
  tmp=$(mktemp); trap 'rm -f "$tmp"' RETURN
  if ! "${CURL[@]}" -X POST -H "Authorization: Bearer $KEY" "${options[@]}" -F "file=@$file" "$BASE/upload" -o "$tmp"; then jq '.status="reconciliation_required"' "$state" > "$state.tmp" && mv "$state.tmp" "$state"; fail "upload response uncertain; reconcile before retry"; fi
  json_file "$tmp"; task=$(jq -r '.task_id // empty' "$tmp"); [[ "$task" =~ ^[A-Za-z0-9_-]+$ ]] || fail "upload returned no valid task_id"
  jq --arg id "$task" '.provider_job_id=$id|.status="submitted"' "$state" > "$state.tmp" && mv "$state.tmp" "$state"
  poll_and_save "$task" "$state" "$output" 120
}
poll_and_save(){
  local task=$1 state=$2 output=$3 deadline=$((SECONDS+${4:-120})) status tmp endpoint=${5:-json} min_seconds=${6:-10}
  while :; do
    tmp=$(mktemp); request_json GET "$BASE/transcriptions/$task/status" "$tmp"; status=$(jq -r '.status // empty' "$tmp"); rm -f "$tmp"
    [ "$status" = completed ] && break; [[ "$status" =~ ^(failed|cancelled|canceled|error|expired|rejected)$ ]] && fail "job ended with status $status"; [ "$SECONDS" -lt "$deadline" ] || fail "polling timeout; use resume with the same job ID"; sleep 2
  done
  case "$endpoint" in
    json) "${CURL[@]}" -H "Authorization: Bearer $KEY" "$BASE/transcriptions/$task" -o "$output"; json_file "$output";;
    markdown) "${CURL[@]}" -H "Authorization: Bearer $KEY" "$BASE/transcriptions/$task/markdown" -o "$output"; [ -s "$output" ] || fail "empty markdown result";;
    speakers) "${CURL[@]}" -H "Authorization: Bearer $KEY" "$BASE/transcriptions/$task/speakers?min_seconds=$min_seconds" -o "$output"; json_file "$output"; jq -e 'type=="object" and (.speakers_count|type)=="number" and (.active_speakers_count|type)=="number" and (.speakers|type)=="array"' "$output" >/dev/null || fail "invalid speakers result";;
    *) fail "unknown result format";;
  esac
  jq --arg endpoint "$endpoint" '.status="completed"|.result_endpoint=$endpoint' "$state" > "$state.tmp" && mv "$state.tmp" "$state"; echo "$task"
}
history(){ local limit=${1:-20}; need_key; [[ "$limit" =~ ^([1-9]|[1-9][0-9]|100)$ ]] || fail "limit must be 1..100"; tmp=$(mktemp); request_json GET "$BASE/transcriptions?limit=$limit" "$tmp"; jq '[.[]|{task_id,status,created_at,completed_at}]' "$tmp"; rm -f "$tmp"; }
resume(){ local task=$1 state=$2 output=$3 timeout=${4:-120} endpoint=${5:-json} min_seconds=${6:-10}; [ -n "$task" ] || fail "job ID is required"; [ -n "$state" ] && [ -n "$output" ] || fail "state and output are required"; [ -e "$state" ] || printf '{"status":"submitted","provider_job_id":"%s","errors":[]}
' "$task" > "$state"; jq -e --arg id "$task" '.provider_job_id==$id and (.status=="submitted" or .status=="timed_out" or .status=="poll_error")' "$state" >/dev/null || fail "state is not resumable"; poll_and_save "$task" "$state" "$output" "$timeout" "$endpoint" "$min_seconds"; }
num(){ [[ ${1:-} =~ ^[0-9]+([.][0-9]+)?$ ]]; }
[ $# -gt 0 ] || { usage; exit 2; }
case $1 in --help|-h) usage; exit 0;; check) shift; [ "${1:-}" = upload ] || fail "only upload is supported"; shift; [ "${1:-}" = --minutes ] || fail "--minutes is required"; preflight "$2";; run) shift; [ "${1:-}" = upload ] || fail "only upload is supported"; shift; run_upload "$@";; resume) shift; task= state= output= timeout=120 endpoint=json min_seconds=10; while [ $# -gt 0 ]; do case $1 in --job-id) task=$2; shift 2;; --state) state=$2; shift 2;; --output) output=$2; shift 2;; --timeout) timeout=$2; shift 2;; --markdown) endpoint=markdown; shift;; --speakers) endpoint=speakers; shift;; --min-seconds) min_seconds=$2; shift 2;; *) fail "unknown resume option: $1";; esac; done; resume "$task" "$state" "$output" "$timeout" "$endpoint" "$min_seconds";; history) shift; [ "${1:-}" = --limit ] && history "$2" || history 20;; *) usage; exit 2;; esac
