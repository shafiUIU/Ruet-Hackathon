#!/usr/bin/env bash
# =============================================================================
#  NIGHT WATCH  -  full test pack for POST /decide  (and GET /health)
#
#  Usage:
#    BASE=https://ruet-hackathon-u437.onrender.com bash nightwatch_tests.sh | tee out.txt
#    SHOW=1  ...   also prints every request body (copy-paste into curl yourself)
#    ONLY=t03,t07  run only some sections
#
#  Every test prints:   ### label / EXPECT: what I derived from the spec / GOT: your reply
#  Needs bash 4+, curl, GNU date (Linux / WSL / Git-Bash). Each request has the
#  grader's 8 s timeout (curl -m 8): if you see HTTP 000 you were too slow.
#
#  Sections
#   t00 health                     t07 out-of-order, gap timeout, STALE_SEQ
#   t01 Night 0 replay + boundaries t08 concurrency (30 parallel withdrawals)
#   t02 ledger / holds / verdicts   t09 isolation between sessions
#   t03 rule-engine semantics       t10 default decisions + hold capacity
#   t04 facts & features (big)      t11 facts echo / disabled rules / retroactive
#   t05 validation (400/409)        t12 numbers > 32 bits
#   t06 idempotency / duplicates    t13 hold capacity per Dhaka hour (midnight)
#
#  NOTE: "EXPECT" lines are MY reading of the statement. Anything marked OBSERVE
#  is not pinned down by the spec - just look at it and decide.
# =============================================================================
BASE="${BASE:-https://ruet-hackathon-u437.onrender.com}"
SHOW="${SHOW:-0}"
ONLY="${ONLY:-}"
declare -A LAST

ACK='200 ACK ["NONE"] matched=[] actions=[]'
FS_OLD='"2026-12-08"'

# ------------------------------------------------------------------ plumbing
h() { printf '\n\n==================== %s ====================\n' "$1"; }

raw() { # label expect body
  local out txt
  out=$(printf '%s' "$3" | curl -s -m 8 -w '\n    -> HTTP %{http_code} in %{time_total}s' -X POST "$BASE/decide" \
        -H 'Content-Type: application/json' --data-binary @-)
  txt=$'\n'"### $1"$'\n'"    EXPECT: $2"
  [ "$SHOW" = 1 ] && txt+=$'\n'"    BODY: $3"
  txt+=$'\n'"    GOT: $out"
  printf '%s\n' "$txt"
}

# time helper: "22:40", "22:40:05", "24:05" (=next day 00:05) or plain minutes-since-midnight
hm() {
  local a=$1 hh mm ss=00 d=10
  if [[ $a == *:* ]]; then IFS=: read -r hh mm ss <<<"$a"; ss=${ss:-00}; hh=$((10#$hh)); mm=$((10#$mm))
  else hh=$((a/60)); mm=$((a%60)); fi
  if [ "$hh" -ge 24 ]; then hh=$((hh-24)); d=11; fi
  printf '2026-12-%02dT%02d:%02d:%02d+06:00' "$d" "$hh" "$mm" $((10#$ss))
}

send() { # label expect sid seq type time extra
  local ts body
  ts=$(hm "$6")
  body=$(printf '{"session_id":"%s","seq":%s,"type":"%s","ts":"%s","received_at":"%s"%s}' "$3" "$4" "$5" "$ts" "$ts" "$7")
  LAST[$4]=$body
  raw "$1" "$2" "$body"
}
ev()  { S=$((S+1)); M=$((M+1)); send "$1" "$2" "$SID" "$S" "$3" "$M" "$4"; }          # auto seq, auto +1 minute
evt() { S=$((S+1)); send "$2" "$3" "$SID" "$S" "$4" "$1" "$5"; }                      # auto seq, explicit time
ru()  { ev "$1" "$ACK" RULES_UPDATE ",\"rules\":${!2}"; }                              # RULES_UPDATE (+1 min), ruleset in var named $2
rut() { evt "$1" "$2" "$ACK" RULES_UPDATE ",\"rules\":${!3}"; }                        # same, explicit time
dup() { raw "$2" "$3" "${LAST[$1]}"; }                                                 # resend stored body of seq $1
mut() { raw "$2" "$3" "$(printf '%s' "${LAST[$1]}" | sed "$4")"; }                     # resend seq $1 with sed-mutated body

cfg() { printf ',"config":{"night_start":"2026-12-10T22:30:00+06:00","night_end":"2026-12-11T04:00:00+06:00","hold_capacity_per_hour":%s,"gap_timeout_ms":1500,"accounts":%s,"rules":%s}' "$3" "$1" "$2"; }
start() { # sid accounts rules cap label expect
  SID=$1; S=1; M=1350; LAST=()
  send "$5" "$6" "$1" 1 SESSION_START 22:30 "$(cfg "$2" "$3" "${4:-5}")"
}

# customer profiles by number (C-<n>)
cu() {
  local seg=SALARIED avg=30000 home=Dhaka age=26-35
  case $1 in
    2) seg=STUDENT; age=18-25;;
    3) seg=ELDERLY; avg=0; home=Rajshahi; age=60+;;
    4) seg=BUSINESS; avg=1000; age=36-45;;
    113) home=Rajshahi;;
  esac
  printf '"customer":{"id":"C-%s","segment":"%s","age_band":"%s","avg_monthly_out":%s,"home_geo":"%s","account_age_days":1460,"last_active_days":1}' "$1" "$seg" "$age" "$avg" "$home"
}
# event bodies (all return text starting with a comma). Account of customer n is A-n.
x_tr()    { printf ',%s,"account_id":"A-%s","amount":%s,"rail":"%s","device_id":"%s","geo":"%s","counterparty":{"account_id":"%s","bank":"Eastern Bank","name":"Payee","first_seen":%s}%s' "$(cu "$1")" "$1" "$2" "${5:-NPSB}" "${DEV:-D-1}" "${7:-Dhaka}" "$3" "$4" "$6"; }   # cust amt cp first_seen [rail] [memo_frag] [geo]
x_bill()  { printf ',%s,"account_id":"A-%s","amount":%s,"biller_category":"ELECTRICITY"' "$(cu "$1")" "$1" "$2"; }
x_cash()  { printf ',%s,"account_id":"A-%s","amount":%s,"agent_id":"%s","geo":"Dhaka"%s' "$(cu "$1")" "$1" "$2" "${3:-AG-1}" "$4"; }                                      # cust amt agent [memo_frag]
x_card()  { printf ',%s,"account_id":"A-%s","amount":%s,"card_id":"%s","merchant":{"id":"M-1","category":"GROCERY","country":"%s"},"entry_mode":"%s"' "$(cu "$1")" "$1" "$2" "${3:-K-1}" "${4:-BD}" "${5:-ONLINE}"; }
x_sal()   { printf ',%s,"account_id":"A-%s","amount":%s,"source":"ACME Ltd"' "$(cu "$1")" "$1" "$2"; }
x_rem()   { printf ',%s,"account_id":"A-%s","amount":%s,"source_country":"SA"' "$(cu "$1")" "$1" "$2"; }
x_login() { printf ',%s,"device_id":"%s","geo":"%s","success":%s' "$(cu "$1")" "$2" "${4:-Dhaka}" "$3"; }                                                                   # cust dev success_json [geo]
x_sim()   { printf ',%s' "$(cu "$1")"; }
x_dev()   { printf ',%s,"old_device_id":"%s","new_device_id":"%s"' "$(cu "$1")" "$2" "$3"; }
x_pw()    { printf ',%s,"device_id":"%s","method":"%s"' "$(cu "$1")" "$2" "$3"; }
x_ben()   { printf ',%s,"beneficiary":{"account_id":"%s","bank":"Eastern Bank","name":"Payee"}' "$(cu "$1")" "$2"; }
x_ver()   { printf ',"ref_seq":%s,"verdict":"%s"' "$1" "$2"; }

# ------------------------------------------------------------------ accounts
ACC_N0='[{"account_id":"A-113","customer_id":"C-113","balance":80000}]'
ACC_N0_BIG='[{"account_id":"A-113","customer_id":"C-113","balance":500000}]'
ACC_A1_10K='[{"account_id":"A-1","customer_id":"C-1","balance":10000}]'
ACC_A1_1K='[{"account_id":"A-1","customer_id":"C-1","balance":1000}]'
ACC_A1_9K='[{"account_id":"A-1","customer_id":"C-1","balance":9000}]'
ACC_A1_1M='[{"account_id":"A-1","customer_id":"C-1","balance":1000000}]'
ACC_A1_20B='[{"account_id":"A-1","customer_id":"C-1","balance":20000000000}]'
ACC_T02='[{"account_id":"A-1","customer_id":"C-1","balance":100000},{"account_id":"A-2","customer_id":"C-2","balance":50000},{"account_id":"A-3","customer_id":"C-3","balance":10000}]'
ACC_T03='[{"account_id":"A-1","customer_id":"C-1","balance":1000000},{"account_id":"A-2","customer_id":"C-2","balance":50000}]'
ACC_T05='[{"account_id":"A-1","customer_id":"C-1","balance":100000},{"account_id":"A-2","customer_id":"C-2","balance":100000}]'

# ------------------------------------------------------------------ rulesets
def() { IFS= read -r -d '' "$1" || true; }

def RS_EMPTY <<'EOF'
{"version":"R-0","default":{"decision":"APPROVE","reason":"NONE"},"rules":[]}
EOF
def RS_DEF_HOLD <<'EOF'
{"version":"D-H","default":{"decision":"HOLD","reason":"NONE"},"rules":[]}
EOF
def RS_DEF_DECL <<'EOF'
{"version":"D-D","default":{"decision":"DECLINE","reason":"NONE"},"rules":[]}
EOF

# Night 0, exactly as the grader sends them
def RS_N0A <<'EOF'
{"version":"R-1","default":{"decision":"APPROVE","reason":"NONE"},"rules":[
 {"id":"R-ATO-02","priority":10,"enabled":true,"text":"If the customer's SIM was swapped 60 minutes ago or less, and it's a transfer to a payee they have never paid before, and on top of both of those either the amount is 50000 Taka or more or the account has already sent 1 or more outgoing payments (transfers, MFS cash-outs, card payments or bill payments) in the 10 minutes before this one, then decline it as an account takeover, freeze the account, and don't check any further rules."}]}
EOF
def RS_N0B <<'EOF'
{"version":"R-2","default":{"decision":"APPROVE","reason":"NONE"},"rules":[
 {"id":"R-ATO-02","priority":10,"enabled":true,"text":"Decline it as an account takeover and freeze the account when three things come together: the customer's latest SIM swap was 60 minutes ago or less, it's a transfer to a payee this customer has never paid before, and either the amount is at least 50000 Taka or this account already made at least 1 outgoing payment (a transfer, MFS cash-out, card payment or bill payment) in the 10 minutes before this one. Once that matches, don't check any further rules."},
 {"id":"R-ATO-03","priority":20,"enabled":true,"text":"If the customer has failed to log in 2 or more times in the 45 minutes before this event, and their SIM was swapped 60 minutes ago or less, hold it for the analysts as an account takeover, and keep checking the rest."}]}
EOF

# T02 ledger
def RS_T02 <<'EOF'
{"version":"L-1","default":{"decision":"APPROVE","reason":"NONE"},"rules":[
 {"id":"R-HOLD","priority":10,"enabled":true,"text":"If the amount is 20000 Taka or more, hold it for the analysts as mule activity, and keep checking the rest."},
 {"id":"R-FRZ","priority":20,"enabled":true,"text":"If the transfer is sent by RTGS, decline it as an account takeover, freeze the account, and don't check any further rules."}]}
EOF

# T03 rule-engine probes
def RS_P1 <<'EOF'
{"version":"P1","default":{"decision":"APPROVE","reason":"NONE"},"rules":[
 {"id":"R-C","priority":20,"enabled":true,"text":"If the amount is 100 Taka or more, hold it for the analysts as a social engineering scam, and keep checking the rest."},
 {"id":"R-B","priority":10,"enabled":true,"text":"If the amount is 100 Taka or more, hold it for the analysts as mule activity, and keep checking the rest."},
 {"id":"R-Z","priority":5,"enabled":true,"text":"If the amount is 99999999 Taka or more, decline it as an account takeover, freeze the account, and don't check any further rules."},
 {"id":"R-A","priority":10,"enabled":true,"text":"If the amount is 100 Taka or more, decline it as card testing, and don't check any further rules."}]}
EOF
def RS_P2 <<'EOF'
{"version":"P2","default":{"decision":"APPROVE","reason":"NONE"},"rules":[
 {"id":"R-D","priority":1,"enabled":false,"text":"If the amount is 1 Taka or more, decline it as card testing, and don't check any further rules."},
 {"id":"R-E","priority":2,"enabled":true,"text":"If the amount is 100 Taka or more, hold it for the analysts as a social engineering scam, and keep checking the rest."}]}
EOF
def RS_P3 <<'EOF'
{"version":"P3","default":{"decision":"APPROVE","reason":"NONE"},"rules":[
 {"id":"R-N1","priority":10,"enabled":true,"text":"If the merchant's country is something other than \"BD\", decline it as card testing, and don't check any further rules."},
 {"id":"R-N2","priority":20,"enabled":true,"text":"If it is not the case that the merchant's country is something other than \"BD\", hold it for the analysts as mule activity, and keep checking the rest."}]}
EOF
def RS_P4 <<'EOF'
{"version":"P4","default":{"decision":"APPROVE","reason":"NONE"},"rules":[
 {"id":"R-T1","priority":10,"enabled":true,"text":"If whether the payee is a new payee equals the number 1, decline it as mule activity, and don't check any further rules."},
 {"id":"R-T2","priority":20,"enabled":true,"text":"If whether the payee is a new payee equals true, decline it as card testing, and don't check any further rules."}]}
EOF
def RS_P5 <<'EOF'
{"version":"P5","default":{"decision":"APPROVE","reason":"NONE"},"rules":[
 {"id":"R-M1","priority":10,"enabled":true,"text":"If the memo contains any of these, ignoring case: \"loan\", \"ঋণ\", \"BKASH\", \"café\", decline it as a social engineering scam, and don't check any further rules."}]}
EOF
def RS_P6 <<'EOF'
{"version":"P6","default":{"decision":"APPROVE","reason":"NONE"},"rules":[
 {"id":"R-M2","priority":10,"enabled":true,"text":"If the memo contains any of these, ignoring case: \"\", decline it as card testing, and don't check any further rules."}]}
EOF
def RS_P7 <<'EOF'
{"version":"P7","default":{"decision":"APPROVE","reason":"NONE"},"rules":[
 {"id":"R-G1","priority":10,"enabled":true,"text":"If the amount is more than 1000 Taka, decline it as card testing, and don't check any further rules."},
 {"id":"R-G2","priority":20,"enabled":true,"text":"If the amount is less than 10 Taka, decline it as card testing, and don't check any further rules."}]}
EOF
def RS_P8 <<'EOF'
{"version":"P8","default":{"decision":"APPROVE","reason":"NONE"},"rules":[
 {"id":"R-S1","priority":10,"enabled":true,"text":"If the customer's segment is none of these: STUDENT, ELDERLY, decline it as a dormant reactivation, and don't check any further rules."},
 {"id":"R-S2","priority":20,"enabled":true,"text":"If the transfer rail is one of these: RTGS, BEFTN, decline it as mule activity, and don't check any further rules."}]}
EOF
def RS_P9 <<'EOF'
{"version":"P9","default":{"decision":"APPROVE","reason":"NONE"},"rules":[
 {"id":"R-E1","priority":1,"enabled":true,"text":"If any one of an empty list of conditions is met, which is never true, decline it as card testing, and don't check any further rules."},
 {"id":"R-E2","priority":2,"enabled":true,"text":"If all of an empty list of conditions are met, which is always true, hold it for the analysts as mule activity, and keep checking the rest."}]}
EOF
def RS_P10 <<'EOF'
{"version":"P10","default":{"decision":"APPROVE","reason":"NONE"},"rules":[
 {"id":"R-U1","priority":10,"enabled":true,"text":"If the customer's risk score is more than 5, decline it as card testing, and don't check any further rules."},
 {"id":"R-U3","priority":20,"enabled":true,"text":"If the number of outgoing payments (transfers, MFS cash-outs, card payments or bill payments) from the same account in the 7 minutes before this one is more than 0, decline it as card testing, and don't check any further rules."}]}
EOF
def RS_P11 <<'EOF'
{"version":"P11","default":{"decision":"APPROVE","reason":"NONE"},"rules":[
 {"id":"R-U2","priority":10,"enabled":true,"text":"If the customer's risk score is missing or null, hold it for the analysts as card testing, and keep checking the rest."}]}
EOF
def RS_MULTI <<'EOF'
{"version":"PM","default":{"decision":"APPROVE","reason":"NONE"},"rules":[
 {"id":"R-1","priority":1,"enabled":true,"text":"If the amount is 100 Taka or more, hold it for the analysts as mule activity, and keep checking the rest."},
 {"id":"R-2","priority":2,"enabled":true,"text":"If the amount is 100 Taka or more, decline it as card testing, and keep checking the rest."}]}
EOF

# T04 facts: first a trivial ruleset, then one that READS many features but never matches
def RS_F_START <<'EOF'
{"version":"F-0","default":{"decision":"APPROVE","reason":"NONE"},"rules":[
 {"id":"R-T","priority":10,"enabled":true,"text":"If the amount is 99999999 Taka or more, decline it as an account takeover, and don't check any further rules."}]}
EOF
def RS_F_BIG <<'EOF'
{"version":"F-1","default":{"decision":"APPROVE","reason":"NONE"},"rules":[
 {"id":"R-F1","priority":10,"enabled":true,"text":"If any one of these is the case: the minutes since the customer's latest SIM swap is more than 99999; the number of failed logins by the customer in the 20 minutes before this event is more than 99999; the number of failed logins by the customer in the 30 minutes before this event is more than 99999; the number of failed logins on the same device in the 30 minutes before this event is more than 99999; the number of different devices used for logins by the customer in the 60 minutes before this event is more than 99999; the minutes since the customer's latest successful login is more than 99999; the minutes since the customer's latest device change is more than 99999; the number of MFS cash-outs from the same account in the 10 minutes before this event is more than 99999; the number of different agents among the MFS cash-outs from the same account in the 90 minutes before this event, counting this event if it qualifies, is more than 99999; the largest amount among the MFS cash-outs from the same account in the 45 minutes before this event is more than 99999999; the number of card payments with the same card in the 30 minutes before this event is more than 99999; the number of bill payments from the same account in the 20 minutes before this event is more than 99999. Then hold it for the analysts as an account takeover, and keep checking the rest."},
 {"id":"R-F2","priority":20,"enabled":true,"text":"If any one of these is the case: the number of outgoing payments (transfers, MFS cash-outs, card payments or bill payments) from the same account in the 10 minutes before this one is more than 99999; the total amount of outgoing payments (transfers, MFS cash-outs, card payments or bill payments) from the same account in the 30 minutes before this one is more than 99999999; the total amount of outgoing payments (transfers, MFS cash-outs, card payments or bill payments) from the same account in the 30 minutes before this one, counting this payment too, is more than 99999999; the largest amount among the transfers from the same account in the 60 minutes before this event is more than 99999999; the total amount of the transfers from the same account to payees never paid before, in the 90 minutes before this event, is more than 99999999; the minutes since the latest outgoing payment (transfer, MFS cash-out, card payment or bill payment) from the same account is more than 99999; the memo of the latest earlier transfer from the same account equals the string \"zzz\"; the memo of the latest earlier transfer or MFS cash-out from the same account equals the string \"zzz\"; the number of different accounts that sent transfers to the same payee in the 15 minutes before this event, counting this transfer, is more than 99999; the total amount of the customer's transfers and logins in the 60 minutes before this event is more than 99999999; the method of the customer's latest password reset equals the string \"zzz\"; the new device of the customer's latest device change equals the string \"zzz\". Then hold it for the analysts as an account takeover, and keep checking the rest."},
 {"id":"R-F3","priority":30,"enabled":true,"text":"If any one of these is the case: the balance the customer could still spend from the account just before this event is more than 99999999; the hour shown on a clock in Dhaka when the event happened is more than 99; the amount as a percentage of the customer's average monthly outgoing amount, rounded down, is more than 99999999; whether the geo of the event is exactly the customer's usual city or district equals the number 1; whether the payee is a new payee equals the number 1; the number of days ago the customer first paid this payee is more than 99999; whether the payee is a confirmed fraudster equals the number 1; the full minutes since the customer last added this payee as a beneficiary is more than 99999. Then hold it for the analysts as an account takeover, and keep checking the rest."}]}
EOF

# T06 / T09 / T11 / T12
def RS_HOLD <<'EOF'
{"version":"H-1","default":{"decision":"APPROVE","reason":"NONE"},"rules":[
 {"id":"R-H","priority":10,"enabled":true,"text":"If the amount is 1 Taka or more, hold it for the analysts as mule activity, and keep checking the rest."}]}
EOF
def RS_FRZ <<'EOF'
{"version":"Z-1","default":{"decision":"APPROVE","reason":"NONE"},"rules":[
 {"id":"R-F","priority":10,"enabled":true,"text":"If the amount is 100 Taka or more, decline it as an account takeover, freeze the account, and don't check any further rules."}]}
EOF
def RS_E1 <<'EOF'
{"version":"E-1","default":{"decision":"APPROVE","reason":"NONE"},"rules":[
 {"id":"R-F1","priority":10,"enabled":true,"text":"If the number of bill payments from the same account in the 20 minutes before this event is more than 99999, decline it as card testing, and don't check any further rules."},
 {"id":"R-F2","priority":20,"enabled":false,"text":"If the number of MFS cash-outs from the same account in the 10 minutes before this event is more than 99999, decline it as card testing, and don't check any further rules."}]}
EOF
def RS_E2 <<'EOF'
{"version":"E-2","default":{"decision":"APPROVE","reason":"NONE"},"rules":[
 {"id":"R-F3","priority":10,"enabled":true,"text":"If the number of MFS cash-outs from the same account in the 10 minutes before this event is more than 99999, hold it for the analysts as card testing, and keep checking the rest."}]}
EOF
def RS_BIG <<'EOF'
{"version":"B-1","default":{"decision":"APPROVE","reason":"NONE"},"rules":[
 {"id":"R-BIG","priority":10,"enabled":true,"text":"If the amount is 4294967296 Taka or more, hold it for the analysts as mule activity, and keep checking the rest."}]}
EOF

run() { [ -z "$ONLY" ] || [[ ",$ONLY," == *",$1,"* ]]; }

# =============================================================================
t00() {
  h "T00 health"
  local out
  out=$(curl -s -m 90 -w '\n    -> HTTP %{http_code} in %{time_total}s' "$BASE/health")
  printf '\n### GET /health\n    EXPECT: 200 {"status":"ok"}\n    GOT: %s\n' "$out"
}

# =============================================================================
t01() {
  h "T01a Night 0 replay (practice night P-03, session S-014)"
  DEV=D-ff02
  start S-014 "$ACC_N0" "$RS_N0A" 5 "N0 seq1 SESSION_START" "$ACK"
  evt 22:40 "N0 seq2 failed login" "$ACK" LOGIN "$(x_login 113 D-ff02 false)"
  # wave order [4,3]: seq4 arrives first, seq3 ~50ms later. Both must be ACK, processed in seq order.
  LAST[3]=$(printf '{"session_id":"%s","seq":3,"type":"LOGIN","ts":"%s","received_at":"%s"%s}' S-014 "$(hm 23:03)" "$(hm 23:03)" "$(x_login 113 D-ff02 false)")
  send "N0 seq4 SIM_SWAP (arrives FIRST - server must hold it for seq3)" "$ACK" S-014 4 SIM_SWAP 23:05 "$(x_sim 113)" &
  sleep 0.05
  send "N0 seq3 failed login (arrives second)" "$ACK" S-014 3 LOGIN 23:03 "$(x_login 113 D-ff02 false)" &
  wait; S=4
  rut 23:10 "N0 seq5 RULES_UPDATE R-2 (new rule reads failed logins that already happened)" RS_N0B
  evt 23:20 "N0 seq6 TRANSFER 15000 new payee" \
    '200 HOLD ["ACCOUNT_TAKEOVER"] matched=["R-ATO-03"] actions=[] bal=65000 facts={"f.mins_since_sim_swap":15,"counterparty.is_new":true,"f.out_count_10m":0,"f.failed_logins_45m":2}' \
    TRANSFER "$(x_tr 113 15000 X-771 null NPSB ',"memo":"invest bonus"')"
  dup 6 "N0 seq6 DUPLICATE (same answer, balance must stay 65000)" 'identical to seq6 above, bal=65000'
  mut 3 "N0 seq3 same seq, different payload" '409 {"error":"PAYLOAD_MISMATCH"}' 's|"success":false|"success":true|'
  evt 23:30 "N0 seq7 SESSION_END" "$ACK" SESSION_END ""
  DEV=

  h "T01b Night 0 rules R-2: decline+freeze path, stop, facts of un-evaluated rule still present"
  start S-T01b "$ACC_N0" "$RS_N0B" 5 "start with R-2" "$ACK"
  evt 22:50 "SIM swap" "$ACK" SIM_SWAP "$(x_sim 113)"
  evt 22:55 "bill 100 (no payee -> is_new missing)" \
    '200 APPROVE ["NONE"] matched=[] bal=79900 facts={"f.mins_since_sim_swap":5,"counterparty.is_new":null,"f.out_count_10m":0,"f.failed_logins_45m":0}' \
    BILL_PAY "$(x_bill 113 100)"
  evt 23:00 "transfer 1000 NEW payee, 1 outgoing in last 10 min, swap 10 min ago" \
    '200 DECLINE ["ACCOUNT_TAKEOVER"] matched=["R-ATO-02"] actions=[{"type":"FREEZE","account_id":"A-113"}] bal=79900 facts={"f.mins_since_sim_swap":10,"counterparty.is_new":true,"f.out_count_10m":1,"f.failed_logins_45m":0}  (all 4 facts present although R-ATO-03 never ran)' \
    TRANSFER "$(DEV=D-ff02 x_tr 113 1000 X-771 null)"
  evt 23:05 "transfer after freeze" '200 DECLINE ["ACCOUNT_FROZEN"] matched=[] actions=[] bal=79900' TRANSFER "$(x_tr 113 100 X-771 "$FS_OLD")"
  evt 23:10 "salary into frozen account is still credited" '200 APPROVE ["NONE"] bal=80400' SALARY_CREDIT "$(x_sal 113 500)"
  evt 23:15 "bill from frozen account" '200 DECLINE ["ACCOUNT_FROZEN"] bal=80400' BILL_PAY "$(x_bill 113 10)"
  evt 23:20 "END" "$ACK" SESSION_END ""

  h "T01c boundaries: SIM swap exactly 60 min, amount 49999 / 50000"
  start S-T01c "$ACC_N0_BIG" "$RS_N0B" 5 "start" "$ACK"
  evt 22:31 "SIM swap at 22:31" "$ACK" SIM_SWAP "$(x_sim 113)"
  evt 23:31 "transfer 49999 new payee, swap exactly 60 min ago, no recent outgoing -> NOT matched" \
    '200 APPROVE ["NONE"] matched=[] bal=450001 facts mins_since_sim_swap=60 is_new=true out_count_10m=0 failed_logins_45m=0' \
    TRANSFER "$(x_tr 113 49999 X-771 null)"
  evt 23:32 "transfer 50000 new payee, swap 61 min ago -> NOT matched (61 > 60)" \
    '200 APPROVE ["NONE"] matched=[] bal=400001 facts mins_since_sim_swap=61 out_count_10m=1' \
    TRANSFER "$(x_tr 113 50000 X-771 null)"
  evt 23:33 "second SIM swap" "$ACK" SIM_SWAP "$(x_sim 113)"
  evt 23:34 "transfer 50000 new payee, swap 1 min ago -> amount>=50000 matches" \
    '200 DECLINE ["ACCOUNT_TAKEOVER"] matched=["R-ATO-02"] actions=[FREEZE A-113] bal=400001 mins_since_sim_swap=1' \
    TRANSFER "$(x_tr 113 50000 X-771 null)"

  h "T01d boundaries: failed-login window [t-45, t] inclusive; HOLD counts as an earlier outgoing payment"
  start S-T01d "$ACC_N0_BIG" "$RS_N0B" 5 "start" "$ACK"
  evt 22:31 "SIM swap" "$ACK" SIM_SWAP "$(x_sim 113)"
  evt 22:45 "failed login at 22:45:00" "$ACK" LOGIN "$(x_login 113 D-9 false)"
  evt 22:50 "failed login at 22:50" "$ACK" LOGIN "$(x_login 113 D-9 false)"
  evt 23:30 "transfer 1000 OLD payee at 23:30 (22:45 is exactly t-45 -> counted: 2 fails; swap 59 min)" \
    '200 HOLD ["ACCOUNT_TAKEOVER"] matched=["R-ATO-03"] bal=499000 facts mins_since_sim_swap=59 is_new=false out_count_10m=0 failed_logins_45m=2' \
    TRANSFER "$(x_tr 113 1000 X-771 "$FS_OLD")"
  evt 23:31 "transfer 1000 OLD payee at 23:31 (22:45 now outside; swap exactly 60; the HOLD above counts as outgoing)" \
    '200 APPROVE ["NONE"] matched=[] bal=498000 facts mins_since_sim_swap=60 is_new=false out_count_10m=1 failed_logins_45m=1' \
    TRANSFER "$(x_tr 113 1000 X-771 "$FS_OLD")"
}

# =============================================================================
t02() {
  h "T02 ledger: credits, funds, INTERNAL, holds, capacity (2/hour), verdicts, freeze"
  start S-T02 "$ACC_T02" "$RS_T02" 2 "start (cap 2/hour)" "$ACK"
  evt 22:35 "seq2 salary +5000 A-1"            '200 APPROVE ["NONE"] bal=105000' SALARY_CREDIT "$(x_sal 1 5000)"
  evt 22:36 "seq3 remittance +2000 A-3"        '200 APPROVE ["NONE"] bal=12000'  REMITTANCE_IN "$(x_rem 3 2000)"
  evt 22:40 "seq4 bill 1000 A-1 (no rule)"     '200 APPROVE ["NONE"] matched=[] bal=104000 facts={}' BILL_PAY "$(x_bill 1 1000)"
  evt 22:45 "seq5 transfer 15000 A-1->X-9"     '200 APPROVE ["NONE"] bal=89000' TRANSFER "$(x_tr 1 15000 X-9 null)"
  evt 22:50 "seq6 A-3 transfers 20000 with 12000 available" '200 DECLINE ["INSUFFICIENT_FUNDS"] matched=[] actions=[] bal=12000' TRANSFER "$(x_tr 3 20000 X-9 null)"
  evt 23:00 "seq7 INTERNAL A-1->A-2 20000 -> HOLD #1 of hour 23" '200 HOLD ["MULE_ACTIVITY"] matched=["R-HOLD"] bal=69000 (A-2 NOT credited yet)' TRANSFER "$(x_tr 1 20000 A-2 null INTERNAL)"
  evt 23:10 "seq8 transfer 25000 -> HOLD #2 of hour 23" '200 HOLD ["MULE_ACTIVITY"] matched=["R-HOLD"] bal=44000' TRANSFER "$(x_tr 1 25000 X-9 null)"
  evt 23:20 "seq9 transfer 30000 -> capacity used up" '200 APPROVE ["HOLD_CAPACITY_EXCEEDED"] matched=["R-HOLD"] actions=[] bal=14000' TRANSFER "$(x_tr 1 30000 X-9 null)"
  evt 23:25 "seq10 verdict LEGIT on seq7 -> captured, A-2 credited 20000" "$ACK" ANALYST_VERDICT "$(x_ver 7 LEGIT)"
  evt 23:26 "seq11 remittance +1000 A-2 (proves A-2 got the 20000)" '200 APPROVE bal=71000' REMITTANCE_IN "$(x_rem 2 1000)"
  evt 23:30 "seq12 verdict FRAUD on seq8 -> 25000 released to A-1" "$ACK" ANALYST_VERDICT "$(x_ver 8 FRAUD)"
  evt 23:31 "seq13 bill 100 A-1 (proves release)" '200 APPROVE bal=38900  (14000+25000-100)' BILL_PAY "$(x_bill 1 100)"
  evt 23:32 "seq14 repeated FRAUD verdict on seq8 -> no further effect" "$ACK" ANALYST_VERDICT "$(x_ver 8 FRAUD)"
  evt 23:33 "seq15 repeated LEGIT on seq7 -> no further effect" "$ACK" ANALYST_VERDICT "$(x_ver 7 LEGIT)"
  evt 23:34 "seq16 FRAUD verdict on seq5 (approved transfer) -> no money effect" "$ACK" ANALYST_VERDICT "$(x_ver 5 FRAUD)"
  evt 23:35 "seq17 verdict on future seq 99 -> no effect" "$ACK" ANALYST_VERDICT "$(x_ver 99 LEGIT)"
  evt 23:36 "seq18 bill 100 A-1 (proves 14000+25000 only once)" '200 APPROVE bal=38800' BILL_PAY "$(x_bill 1 100)"
  evt 23:37 "seq19 A-2 transfer 20000: capacity NOT restored by resolved holds" '200 APPROVE ["HOLD_CAPACITY_EXCEEDED"] matched=["R-HOLD"] bal=51000' TRANSFER "$(x_tr 2 20000 X-9 null)"
  evt 23:40 "seq20 A-1 RTGS 1000 -> decline + freeze" '200 DECLINE ["ACCOUNT_TAKEOVER"] matched=["R-FRZ"] actions=[{"type":"FREEZE","account_id":"A-1"}] bal=38800' TRANSFER "$(x_tr 1 1000 X-9 null RTGS)"
  evt 23:41 "seq21 A-1 again -> ACCOUNT_FROZEN" '200 DECLINE ["ACCOUNT_FROZEN"] matched=[] actions=[] bal=38800' TRANSFER "$(x_tr 1 500 X-9 null)"
  evt 23:42 "seq22 salary into frozen A-1 still credited" '200 APPROVE ["NONE"] bal=39800' SALARY_CREDIT "$(x_sal 1 1000)"
  evt 24:05 "seq23 00:05 next day: new hour -> A-2 20000 HOLD allowed again" '200 HOLD ["MULE_ACTIVITY"] matched=["R-HOLD"] bal=31000' TRANSFER "$(x_tr 2 20000 X-9 null)"
  evt 24:10 "seq24 END" "$ACK" SESSION_END ""
}

# =============================================================================
t03() {
  h "T03 rule-engine semantics (one session, many RULES_UPDATEs)"
  start S-T03 "$ACC_T03" "$RS_EMPTY" 100 "start with empty ruleset" "$ACK"
  ev "P0 default APPROVE, no rules" '200 APPROVE ["NONE"] matched=[] actions=[] bal=999900 facts={}' BILL_PAY "$(x_bill 1 100)"

  ru "P1 update: ties by id, priority, stop" RS_P1
  ev "P1 bill 500: order R-Z(5) R-A(10) R-B(10) ...; R-A matches+stops" '200 DECLINE ["CARD_TESTING"] matched=["R-A"] actions=[] bal=999900' BILL_PAY "$(x_bill 1 500)"
  ev "P1 bill 50: nothing matches" '200 APPROVE ["NONE"] matched=[] bal=999850' BILL_PAY "$(x_bill 1 50)"

  ru "P2 update: disabled rule is skipped" RS_P2
  ev "P2 bill 500: only R-E" '200 HOLD ["SOCIAL_ENGINEERING_SCAM"] matched=["R-E"] bal=999350' BILL_PAY "$(x_bill 1 500)"
  ev "P2 bill 50" '200 APPROVE ["NONE"] matched=[] bal=999300' BILL_PAY "$(x_bill 1 50)"

  ru "P3 update: missing facts + not + neq" RS_P3
  ev "P3 BILL_PAY has no merchant: neq is false, not(neq) is TRUE -> R-N2" '200 HOLD ["MULE_ACTIVITY"] matched=["R-N2"] bal=998800' BILL_PAY "$(x_bill 1 500)"
  ev "P3 card in US -> R-N1" '200 DECLINE ["CARD_TESTING"] matched=["R-N1"] actions=[] bal=998800' CARD_TXN "$(x_card 1 500 K-1 US)"
  ev "P3 card in BD -> R-N1 false, R-N2 true" '200 HOLD ["MULE_ACTIVITY"] matched=["R-N2"] bal=998300' CARD_TXN "$(x_card 1 500 K-2 BD)"

  ru "P4 update: strict types (eq number 1 never matches a boolean)" RS_P4
  ev "P4 transfer to NEW payee" '200 DECLINE ["CARD_TESTING"] matched=["R-T2"] facts={"counterparty.is_new":true} bal=998300' TRANSFER "$(x_tr 1 1000 X-9 null)"
  ev "P4 transfer to OLD payee" '200 APPROVE ["NONE"] matched=[] facts={"counterparty.is_new":false} bal=997300' TRANSFER "$(x_tr 1 1000 X-9 "$FS_OLD")"
  ev "P4 bill: counterparty facts do not apply -> null" '200 APPROVE ["NONE"] matched=[] facts={"counterparty.is_new":null} bal=996300' BILL_PAY "$(x_bill 1 1000)"

  ru "P5 update: contains_any (case, Bangla, NFC)" RS_P5
  ev "P5 memo 'Pay LOAN back'"        '200 DECLINE ["SOCIAL_ENGINEERING_SCAM"] matched=["R-M1"] bal=996300' TRANSFER "$(x_tr 1 100 X-9 "$FS_OLD" '' ',"memo":"Pay LOAN back"')"
  ev "P5 memo Bangla 'ঋণ শোধ'"        '200 DECLINE matched=["R-M1"]' TRANSFER "$(x_tr 1 100 X-9 "$FS_OLD" '' ',"memo":"ঋণ শোধ"')"
  ev "P5 memo 'Bkash number'"          '200 DECLINE matched=["R-M1"]' TRANSFER "$(x_tr 1 100 X-9 "$FS_OLD" '' ',"memo":"Bkash number"')"
  ev "P5 memo 'CAFE\\u0301 bill' (decomposed e+acute vs composed é)" '200 DECLINE matched=["R-M1"]' TRANSFER "$(x_tr 1 100 X-9 "$FS_OLD" '' ',"memo":"CAFE\u0301 bill"')"
  ev "P5 memo 'invest bonus'"          '200 APPROVE bal=996200' TRANSFER "$(x_tr 1 100 X-9 "$FS_OLD" '' ',"memo":"invest bonus"')"
  ev "P5 memo null"                    '200 APPROVE bal=996100' TRANSFER "$(x_tr 1 100 X-9 "$FS_OLD" '' ',"memo":null')"
  ev "P5 memo absent"                  '200 APPROVE bal=996000' TRANSFER "$(x_tr 1 100 X-9 "$FS_OLD")"
  ev "P5 memo \"\" (present, no element matches)" '200 APPROVE bal=995900' TRANSFER "$(x_tr 1 100 X-9 "$FS_OLD" '' ',"memo":""')"
  ev "P5 MFS cash-out memo 'quick LOAN'" '200 DECLINE matched=["R-M1"]' MFS_CASHOUT "$(x_cash 1 100 AG-1 ',"memo":"quick LOAN"')"

  ru "P6 update: empty-string element matches any PRESENT string" RS_P6
  ev "P6 memo \"\""   '200 DECLINE ["CARD_TESTING"] matched=["R-M2"]' TRANSFER "$(x_tr 1 100 X-9 "$FS_OLD" '' ',"memo":""')"
  ev "P6 memo 'x'"    '200 DECLINE matched=["R-M2"]' TRANSFER "$(x_tr 1 100 X-9 "$FS_OLD" '' ',"memo":"x"')"
  ev "P6 memo null"   '200 APPROVE bal=995800' TRANSFER "$(x_tr 1 100 X-9 "$FS_OLD" '' ',"memo":null')"
  ev "P6 memo absent" '200 APPROVE bal=995700' TRANSFER "$(x_tr 1 100 X-9 "$FS_OLD")"

  ru "P7 update: gt / lt boundaries" RS_P7
  ev "P7 amount 1000 (not more than 1000)" '200 APPROVE bal=994700' BILL_PAY "$(x_bill 1 1000)"
  ev "P7 amount 1001" '200 DECLINE matched=["R-G1"] bal=994700' BILL_PAY "$(x_bill 1 1001)"
  ev "P7 amount 10 (not less than 10)" '200 APPROVE bal=994690' BILL_PAY "$(x_bill 1 10)"
  ev "P7 amount 9" '200 DECLINE matched=["R-G2"] bal=994690' BILL_PAY "$(x_bill 1 9)"

  ru "P8 update: not_in / in" RS_P8
  ev "P8 SALARIED customer (none of STUDENT, ELDERLY)" '200 DECLINE ["DORMANT_REACTIVATION"] matched=["R-S1"] bal=994690' BILL_PAY "$(x_bill 1 100)"
  ev "P8 STUDENT customer A-2 bill" '200 APPROVE ["NONE"] matched=[] bal=49900' BILL_PAY "$(x_bill 2 100)"
  ev "P8 STUDENT transfer by BEFTN" '200 DECLINE ["MULE_ACTIVITY"] matched=["R-S2"] bal=49900' TRANSFER "$(x_tr 2 100 X-9 "$FS_OLD" BEFTN)"
  ev "P8 STUDENT transfer by NPSB" '200 APPROVE ["NONE"] bal=49800' TRANSFER "$(x_tr 2 100 X-9 "$FS_OLD" NPSB)"

  ru "P9 update: empty any / empty all" RS_P9
  ev "P9 any-of-empty never true; all-of-empty always true" '200 HOLD ["MULE_ACTIVITY"] matched=["R-E2"] bal=994490' BILL_PAY "$(x_bill 1 200)"

  ru "P10 update: undefined fact / undefined window => MISSING => leaf false" RS_P10
  ev "P10 risk score + 7-minute window are not in the keyword table" '200 APPROVE ["NONE"] matched=[] bal=994390 (never invent a value)' BILL_PAY "$(x_bill 1 100)"
  ru "P11 update: is_missing on an undefined fact" RS_P11
  ev "P11 undefined counts as missing -> is_missing TRUE" '200 HOLD ["CARD_TESTING"] matched=["R-U2"] bal=994290' BILL_PAY "$(x_bill 1 100)"

  ru "P12 update: two rules that both match and both keep checking" RS_MULTI
  ev "P12 OBSERVE: matched_rules should be [\"R-1\",\"R-2\"]; how decision/reason_codes combine is not pinned down by the spec" 'OBSERVE' BILL_PAY "$(x_bill 1 100)"
  ev "END" "$ACK" SESSION_END ""
}

# =============================================================================
t04() {
  h "T04 every feature/built-in fact echoed in 'facts' (single probe at the end)"
  start S-T04 "$ACC_A1_1M" "$RS_F_START" 5 "start (trivial rule)" "$ACK"
  evt 22:35 "SIM swap"                         "$ACK" SIM_SWAP "$(x_sim 1)"
  evt 22:40 "failed login D-1 (22:40:00)"      "$ACK" LOGIN "$(x_login 1 D-1 false)"
  evt 22:41 "failed login D-1"                 "$ACK" LOGIN "$(x_login 1 D-1 false)"
  evt 22:42 "successful login D-2"             "$ACK" LOGIN "$(x_login 1 D-2 true)"
  evt 22:45 "beneficiary add X-5"              "$ACK" BENEFICIARY_ADD "$(x_ben 1 X-5)"
  evt 22:50 "cash-out 2000 agent AG-1"         '200 APPROVE' MFS_CASHOUT "$(x_cash 1 2000 AG-1 ',"memo":"m1"')"
  evt 22:52 "cash-out 3000 agent AG-2"         '200 APPROVE' MFS_CASHOUT "$(x_cash 1 3000 AG-2)"
  evt 22:53 "card 50 K-1"                      '200 APPROVE' CARD_TXN "$(x_card 1 50 K-1)"
  evt 22:54 "card 80 K-1"                      '200 APPROVE' CARD_TXN "$(x_card 1 80 K-1)"
  evt 22:55 "bill 100"                         '200 APPROVE' BILL_PAY "$(x_bill 1 100)"
  evt 22:56 "transfer 5000 to NEW payee X-5, memo hello" '200 APPROVE' TRANSFER "$(x_tr 1 5000 X-5 null NPSB ',"memo":"hello"')"
  rut 22:58 "RULES_UPDATE: rules that read ~35 facts (never match)" RS_F_BIG
  evt 23:00 "PROBE transfer 1000 -> X-5 (first paid 2026-12-08)" \
'200 APPROVE ["NONE"] matched=[] actions=[] bal=988770, facts must be EXACTLY these (event.* not echoed):
      {"f.mins_since_sim_swap":25,"f.failed_logins_20m":2,"f.failed_logins_30m":2,"f.dev_fail_30m":2,"f.devices_60m":2,
       "f.mins_since_login":18,"f.mins_since_device_change":null,"f.cashouts_10m":2,"f.agents_90m":2,"f.cash_max_45m":3000,
       "f.card_30m":null,"f.bills_20m":1,"f.out_count_10m":6,"f.out_sum_30m":10230,"f.out_sum_30m_inc":11230,
       "f.tr_max_60m":5000,"f.out_new_sum_90m":5000,"f.mins_since_out":4,"f.last_memo":"hello","f.last_out_memo":"hello",
       "f.senders_15m":1,"f.cust_amt_60m":5000,"f.last_reset_method":null,"f.new_device":null,
       "account.balance":989770,"txn.hour":23,"txn.geo_is_home":true,"txn.amount_pct_of_monthly_avg":3,
       "counterparty.is_new":false,"counterparty.first_seen_days":2,"counterparty.confirmed_fraud":false,
       "counterparty.mins_since_beneficiary_add":15}' \
    TRANSFER "$(x_tr 1 1000 X-5 "$FS_OLD")"
  evt 23:10 "END" "$ACK" SESSION_END ""
}

# =============================================================================
t05() {
  h "T05 validation: status + error code (invalid events change nothing and do NOT use up seq 2)"
  local VALID
  start S-T05 "$ACC_T05" "$RS_EMPTY" 5 "start" "$ACK"
  VALID=$(printf '{"session_id":"S-T05","seq":2,"type":"TRANSFER","ts":"%s","received_at":"%s"%s}' "$(hm 22:40)" "$(hm 22:40)" "$(x_tr 1 1000 X-9 null)")
  inv() { raw "$1" "$2" "$(printf '%s' "$VALID" | sed "$3")"; }

  echo; echo "--- MALFORMED_JSON"
  raw "truncated JSON"        '400 {"error":"MALFORMED_JSON"}' '{"session_id":"S-T05","seq":2,'
  raw "JSON array"            '400 {"error":"MALFORMED_JSON"}' '[1,2,3]'
  raw "JSON string"           '400 {"error":"MALFORMED_JSON"}' '"just a string"'
  raw "JSON null"             '400 {"error":"MALFORMED_JSON"}' 'null'
  raw "number"                '400 {"error":"MALFORMED_JSON"}' '42'
  raw "empty body"            '400 {"error":"MALFORMED_JSON"}' ''
  raw "not JSON at all"       '400 {"error":"MALFORMED_JSON"}' 'hello world'

  echo; echo "--- MISSING_FIELD (absent or null)"
  inv "session_id absent"     '400 MISSING_FIELD' 's|"session_id":"S-T05",||'
  inv "seq absent"            '400 MISSING_FIELD' 's|"seq":2,||'
  inv "type absent"           '400 MISSING_FIELD' 's|"type":"TRANSFER",||'
  inv "ts absent"             '400 MISSING_FIELD' 's|"ts":"[^"]*",||'
  inv "amount absent"         '400 MISSING_FIELD' 's|"amount":1000,||'
  inv "amount null"           '400 MISSING_FIELD' 's|"amount":1000|"amount":null|'
  inv "account_id absent"     '400 MISSING_FIELD' 's|"account_id":"A-1",||'
  inv "rail absent"           '400 MISSING_FIELD' 's|"rail":"NPSB",||'
  inv "device_id absent"      '400 MISSING_FIELD' 's|"device_id":"D-1",||'
  inv "geo absent"            '400 MISSING_FIELD' 's|"geo":"Dhaka",||'
  inv "counterparty absent"   '400 MISSING_FIELD' 's|,"counterparty":{[^}]*}||'
  inv "counterparty.first_seen KEY absent (null value is fine, missing key is not)" '400 MISSING_FIELD' 's|,"first_seen":null||'
  inv "counterparty.bank absent" '400 MISSING_FIELD' 's|"bank":"Eastern Bank",||'
  inv "customer absent"       '400 MISSING_FIELD' 's|,"customer":{[^}]*}||'
  inv "customer.id absent"    '400 MISSING_FIELD' 's|"id":"C-1",||'
  inv "customer.home_geo null" '400 MISSING_FIELD' 's|"home_geo":"Dhaka"|"home_geo":null|'
  inv "customer.avg_monthly_out absent" '400 MISSING_FIELD' 's|"avg_monthly_out":30000,||'
  send "LOGIN without success"      '400 MISSING_FIELD' S-T05 2 LOGIN 22:40 "$(x_login 1 D-1 true | sed 's|,"success":true||')"
  send "ANALYST_VERDICT no ref_seq" '400 MISSING_FIELD' S-T05 2 ANALYST_VERDICT 22:40 ',"verdict":"FRAUD"'
  send "ANALYST_VERDICT no verdict" '400 MISSING_FIELD' S-T05 2 ANALYST_VERDICT 22:40 ',"ref_seq":1'
  send "MFS_CASHOUT no agent_id"    '400 MISSING_FIELD' S-T05 2 MFS_CASHOUT 22:40 "$(x_cash 1 100 | sed 's|"agent_id":"AG-1",||')"
  send "SESSION_START without config" '400 MISSING_FIELD' S-T05 2 SESSION_START 22:40 ''
  send "RULES_UPDATE without rules"   '400 MISSING_FIELD' S-T05 2 RULES_UPDATE 22:40 ''

  echo; echo "--- INVALID_FIELD (wrong type / impossible value)"
  inv "amount 0"              '400 INVALID_FIELD' 's|"amount":1000|"amount":0|'
  inv "amount -5"             '400 INVALID_FIELD' 's|"amount":1000|"amount":-5|'
  inv "amount 10.5"           '400 INVALID_FIELD' 's|"amount":1000|"amount":10.5|'
  inv "amount \"1000\" (string)" '400 INVALID_FIELD' 's|"amount":1000|"amount":"1000"|'
  inv "amount true"           '400 INVALID_FIELD' 's|"amount":1000|"amount":true|'
  inv "amount 1000.0"         'OBSERVE: JSON 1000.0 - integer-valued float; spec says "integer"' 's|"amount":1000|"amount":1000.0|'
  inv "rail SWIFT"            '400 INVALID_FIELD' 's|"rail":"NPSB"|"rail":"SWIFT"|'
  inv "rail lowercase npsb"   '400 INVALID_FIELD' 's|"rail":"NPSB"|"rail":"npsb"|'
  inv "ts with space"         '400 INVALID_FIELD' 's|"ts":"[^"]*"|"ts":"2026-12-10 22:40:00"|'
  inv "ts with Z"             '400 INVALID_FIELD' 's|"ts":"[^"]*"|"ts":"2026-12-10T16:40:00Z"|'
  inv "ts without offset"     '400 INVALID_FIELD' 's|"ts":"[^"]*"|"ts":"2026-12-10T22:40:00"|'
  inv "ts with fraction"      '400 INVALID_FIELD' 's|"ts":"[^"]*"|"ts":"2026-12-10T22:40:00.5+06:00"|'
  inv "ts garbage"            '400 INVALID_FIELD' 's|"ts":"[^"]*"|"ts":"yesterday"|'
  inv "ts impossible date (Feb 30)" '400 INVALID_FIELD' 's|"ts":"[^"]*"|"ts":"2026-02-30T22:40:00+06:00"|'
  inv "ts hour 25"            '400 INVALID_FIELD' 's|"ts":"[^"]*"|"ts":"2026-12-10T25:40:00+06:00"|'
  inv "ts is a number"        '400 INVALID_FIELD' 's|"ts":"[^"]*"|"ts":1765400000|'
  inv "seq \"2\" string"      '400 INVALID_FIELD' 's|"seq":2,|"seq":"2",|'
  inv "seq 0"                 '400 INVALID_FIELD' 's|"seq":2,|"seq":0,|'
  inv "seq -1"                '400 INVALID_FIELD' 's|"seq":2,|"seq":-1,|'
  inv "seq 2.5"               '400 INVALID_FIELD' 's|"seq":2,|"seq":2.5,|'
  inv "customer.segment ALIEN" '400 INVALID_FIELD' 's|"segment":"SALARIED"|"segment":"ALIEN"|'
  inv "customer.age_band 99+" '400 INVALID_FIELD' 's|"age_band":"26-35"|"age_band":"99+"|'
  inv "customer.avg_monthly_out string" '400 INVALID_FIELD' 's|"avg_monthly_out":30000|"avg_monthly_out":"abc"|'
  inv "first_seen malformed date" '400 INVALID_FIELD' 's|"first_seen":null|"first_seen":"10-12-2026"|'
  inv "first_seen number"     '400 INVALID_FIELD' 's|"first_seen":null|"first_seen":5|'
  inv "memo is a number"      '400 INVALID_FIELD' 's|"first_seen":null}|"first_seen":null},"memo":5|'
  inv "account_id is a number" '400 INVALID_FIELD' 's|"account_id":"A-1"|"account_id":123|'
  inv "device_id is a number" '400 INVALID_FIELD' 's|"device_id":"D-1"|"device_id":7|'
  inv "customer is a string"  '400 INVALID_FIELD' 's|"customer":{[^}]*}|"customer":"C-1"|'
  send "LOGIN success=\"yes\""  '400 INVALID_FIELD' S-T05 2 LOGIN 22:40 "$(x_login 1 D-1 '"yes"')"
  send "CARD_TXN entry_mode TAP" '400 INVALID_FIELD' S-T05 2 CARD_TXN 22:40 "$(x_card 1 100 K-1 BD TAP)"
  send "ANALYST_VERDICT verdict MAYBE" '400 INVALID_FIELD' S-T05 2 ANALYST_VERDICT 22:40 "$(x_ver 1 MAYBE)"
  send "ANALYST_VERDICT ref_seq \"1\"" '400 INVALID_FIELD' S-T05 2 ANALYST_VERDICT 22:40 ',"ref_seq":"1","verdict":"FRAUD"'
  send "SALARY_CREDIT amount 0" '400 INVALID_FIELD' S-T05 2 SALARY_CREDIT 22:40 "$(x_sal 1 0)"
  send "REMITTANCE_IN amount -1" '400 INVALID_FIELD' S-T05 2 REMITTANCE_IN 22:40 "$(x_rem 1 -1)"

  echo; echo "--- UNKNOWN_TYPE / UNKNOWN_SESSION / UNKNOWN_ACCOUNT"
  inv "type FOO"              '400 UNKNOWN_TYPE' 's|"type":"TRANSFER"|"type":"FOO"|'
  inv "type lowercase transfer" '400 UNKNOWN_TYPE' 's|"type":"TRANSFER"|"type":"transfer"|'
  inv "type empty string"     '400 UNKNOWN_TYPE' 's|"type":"TRANSFER"|"type":""|'
  inv "session never started" '400 UNKNOWN_SESSION' 's|"S-T05"|"S-NOPE"|'
  send "non-START event for never-started session" '400 UNKNOWN_SESSION' S-NOPE-2 1 SESSION_END 22:30 ''
  inv "account A-999"         '400 UNKNOWN_ACCOUNT' 's|"account_id":"A-1"|"account_id":"A-999"|'
  inv "INTERNAL payee A-999"  '400 UNKNOWN_ACCOUNT' 's|"rail":"NPSB"|"rail":"INTERNAL"|;s|"account_id":"X-9"|"account_id":"A-999"|'
  inv "INTERNAL payee X-9 (not an A- account)" 'OBSERVE: probably 400 UNKNOWN_ACCOUNT' 's|"rail":"NPSB"|"rail":"INTERNAL"|'
  send "SALARY_CREDIT to A-999" '400 UNKNOWN_ACCOUNT' S-T05 2 SALARY_CREDIT 22:40 "$(x_sal 1 100 | sed 's|A-1|A-999|')"
  send "BILL_PAY from A-999"    '400 UNKNOWN_ACCOUNT' S-T05 2 BILL_PAY 22:40 "$(x_bill 1 100 | sed 's|A-1|A-999|')"

  echo; echo "--- after ALL the invalid events above, seq 2 must still be free"
  LAST[2]="$VALID"; S=2
  raw "VALID seq2 transfer 1000" '200 APPROVE ["NONE"] matched=[] actions=[] bal=99000 facts={}' "$VALID"
  evt 22:41 "seq3 INTERNAL A-1->A-2 500 with memo:null and an unknown extra field (ignored)" '200 APPROVE bal=98500' TRANSFER "$(x_tr 1 500 A-2 null INTERNAL ',"memo":null,"zzz":123')"
  evt 22:42 "seq4 remittance +1 to A-2 (proves INTERNAL credit)" '200 APPROVE bal=100501' REMITTANCE_IN "$(x_rem 2 1)"
  evt 22:43 "seq5 login with extra unknown field" "$ACK" LOGIN "$(x_login 1 D-1 true | sed 's|$|,"risk_hint":"high"|')"
  raw "seq3 re-sent with a different amount (valid JSON, same seq)" '409 {"error":"PAYLOAD_MISMATCH"}' "$(printf '%s' "${LAST[3]}" | sed 's|"amount":500|"amount":501|')"
}

# =============================================================================
t06() {
  h "T06 idempotency: duplicates answer with the FIRST response, even after rule changes"
  start S-T06 "$ACC_A1_10K" "$RS_EMPTY" 5 "start" "$ACK"
  dup 1 "duplicate of seq1 SESSION_START" "$ACK"
  evt 22:40 "seq2 bill 1000" '200 APPROVE ["NONE"] bal=9000' BILL_PAY "$(x_bill 1 1000)"
  dup 2 "duplicate seq2 (must still say bal=9000, NOT 8000)" '200 APPROVE bal=9000'
  echo; echo "--- 5 identical copies of seq2 at the same instant (money must move once)"
  for i in 1 2 3 4 5; do raw "parallel dup #$i of seq2" '200 APPROVE bal=9000 (all five identical)' "${LAST[2]}" & done; wait
  evt 22:41 "seq3 salary +1 (proves exactly one debit: 9001)" '200 APPROVE bal=9001' SALARY_CREDIT "$(x_sal 1 1)"
  mut 2 "seq2 same seq, amount changed" '409 {"error":"PAYLOAD_MISMATCH"}' 's|"amount":1000|"amount":1001|'
  mut 2 "seq2 same seq, type changed to MFS_CASHOUT-ish" '409 {"error":"PAYLOAD_MISMATCH"}' 's|"type":"BILL_PAY"|"type":"SALARY_CREDIT"|'
  mut 2 "seq2 same seq, only ts changed" '409 {"error":"PAYLOAD_MISMATCH"}' 's|T22:40:00|T22:40:01|g'
  mut 1 "seq1 same seq, balance changed in config" '409 {"error":"PAYLOAD_MISMATCH"}' 's|"balance":10000|"balance":10001|'
  rut 22:45 "seq4 RULES_UPDATE: everything >=1 Taka is now HOLD" RS_HOLD
  dup 2 "duplicate seq2 AFTER the rules changed" '200 APPROVE ["NONE"] matched=[] bal=9000 (original answer, not HOLD)'
  dup 4 "duplicate of the RULES_UPDATE" "$ACK"
  evt 22:50 "seq5 bill 500 -> HOLD under new rules" '200 HOLD ["MULE_ACTIVITY"] matched=["R-H"] bal=8501' BILL_PAY "$(x_bill 1 500)"
  dup 5 "duplicate seq5 (HOLD, balance not reserved twice)" '200 HOLD bal=8501'
  evt 22:55 "seq6 END" "$ACK" SESSION_END ""
  dup 5 "duplicate seq5 after SESSION_END" '200 HOLD bal=8501'
}

# =============================================================================
t07() {
  h "T07 out-of-order, gap timeout (1500 ms), STALE_SEQ   (needs GNU date)"
  start S-T07 "$ACC_A1_1K" "$RS_EMPTY" 5 "start (balance 1000)" "$ACK"

  echo; echo "--- O1: seq3 arrives BEFORE seq2; result must be as if 2 ran first"
  send "O1 seq3 bill 5500 (arrives first; needs seq2's salary)" '200 APPROVE ["NONE"] bal=500 (after waiting for seq2)' S-T07 3 BILL_PAY 22:41 "$(x_bill 1 5500)" &
  sleep 0.05
  send "O1 seq2 salary +5000"                                    '200 APPROVE bal=6000' S-T07 2 SALARY_CREDIT 22:40 "$(x_sal 1 5000)" &
  wait

  echo; echo "--- O2: seq4 is LOST. seq5 must be answered after ~1.5 s, not 8 s, not never"
  local t0 t1
  t0=$(date +%s%N)
  send "O2 seq5 bill 100 (seq4 never sent)" '200 APPROVE bal=400  (expect ~1500-2000 ms)' S-T07 5 BILL_PAY 22:45 "$(x_bill 1 100)"
  t1=$(date +%s%N); echo "    elapsed: $(( (t1-t0)/1000000 )) ms"
  echo "    (sleeping 5 s, then the late copy of seq4 shows up)"; sleep 5
  send "O2 late seq4 (slot was given up)" '409 {"error":"STALE_SEQ"}' S-T07 4 BILL_PAY 22:44 "$(x_bill 1 50)"
  dup 5 "O2 seq5 duplicate" '200 APPROVE bal=400'

  echo; echo "--- O3: seq10,9,8,7,6 arrive in REVERSE, 50 ms apart; must be applied 6,7,8,9,10"
  local spec q a tm ex
  for spec in "10 100 22:50 200_DECLINE_INSUFFICIENT_FUNDS_bal=0" "9 100 22:49 200_APPROVE_bal=0" "8 50 22:48 200_APPROVE_bal=100" "7 150 22:47 200_APPROVE_bal=150" "6 100 22:46 200_APPROVE_bal=300"; do
    read -r q a tm ex <<<"$spec"
    send "O3 seq$q bill $a" "${ex//_/ }" S-T07 "$q" BILL_PAY "$tm" "$(x_bill 1 "$a")" &
    sleep 0.05
  done
  wait
  send "seq11 END" "$ACK" S-T07 11 SESSION_END 22:55 ""
}

# =============================================================================
t08() {
  h "T08 concurrency: 30 withdrawals of 1000 against a 10000 balance, all at once, random order"
  start S-T08 "$ACC_A1_10K" "$RS_EMPTY" 5 "start (balance 10000)" "$ACK"
  rm -rf /tmp/nw_conc; mkdir -p /tmp/nw_conc
  local i ts body
  for i in $(seq 2 31 | sort -R); do
    ts=$(hm $((1350+i)))
    body=$(printf '{"session_id":"S-T08","seq":%s,"type":"BILL_PAY","ts":"%s","received_at":"%s"%s}' "$i" "$ts" "$ts" "$(x_bill 1 1000)")
    curl -s -m 8 -X POST "$BASE/decide" -H 'Content-Type: application/json' -d "$body" > "/tmp/nw_conc/$i.json" &
  done
  wait
  echo; echo "per seq (EXPECT seq2..11 = APPROVE with bal 9000,8000,...,0 ; seq12..31 = DECLINE INSUFFICIENT_FUNDS bal 0):"
  for i in $(seq 2 31); do
    printf '  seq %-2s ' "$i"
    grep -o '"decision": *"[A-Z]*"' "/tmp/nw_conc/$i.json" | head -1 | tr '\n' ' '
    grep -o '"balance_after": *-\?[0-9]*' "/tmp/nw_conc/$i.json" | tr '\n' ' '
    echo
  done
  echo "APPROVE count   (expect 10): $(grep -l '"decision": *"APPROVE"' /tmp/nw_conc/*.json 2>/dev/null | wc -l)"
  echo "INSUFFICIENT    (expect 20): $(grep -l 'INSUFFICIENT_FUNDS' /tmp/nw_conc/*.json 2>/dev/null | wc -l)"
  echo "negative balance (expect 0): $(grep -l '"balance_after": *-' /tmp/nw_conc/*.json 2>/dev/null | wc -l)"
  echo "non-200 / empty  (expect 0): $(find /tmp/nw_conc -name '*.json' -size 0 | wc -l)"
  S=31
  evt 23:10 "seq32 salary +1 (final balance must be exactly 1)" '200 APPROVE bal=1' SALARY_CREDIT "$(x_sal 1 1)"
  evt 23:11 "seq33 END" "$ACK" SESSION_END ""
}

# =============================================================================
t09() {
  h "T09 isolation: two nights, same account id A-1 and same seqs, run at the same time"
  SID=S-T09A; S=1; M=1350; LAST=()
  send "A start (bal 1000, freeze rule)" "$ACK" S-T09A 1 SESSION_START 22:30 "$(cfg "$ACC_A1_1K" "$RS_FRZ" 5)"
  send "B start (bal 9000, no rules)"    "$ACK" S-T09B 1 SESSION_START 22:30 "$(cfg "$ACC_A1_9K" "$RS_EMPTY" 5)"
  send "A seq2 transfer 500 (parallel)" '200 DECLINE ["ACCOUNT_TAKEOVER"] matched=["R-F"] actions=[FREEZE A-1] bal=1000' S-T09A 2 TRANSFER 22:40 "$(x_tr 1 500 X-9 null)" &
  send "B seq2 transfer 500 (parallel)" '200 APPROVE ["NONE"] actions=[] bal=8500' S-T09B 2 TRANSFER 22:40 "$(x_tr 1 500 X-9 null)" &
  wait
  send "A seq3 bill 50 -> A-1 frozen in A" '200 DECLINE ["ACCOUNT_FROZEN"] bal=1000' S-T09A 3 BILL_PAY 22:41 "$(x_bill 1 50)"
  send "B seq3 bill 50 -> A-1 NOT frozen in B" '200 APPROVE bal=8450' S-T09B 3 BILL_PAY 22:41 "$(x_bill 1 50)"
  send "A seq4 END" "$ACK" S-T09A 4 SESSION_END 22:50 ""
  send "B seq4 END" "$ACK" S-T09B 4 SESSION_END 22:50 ""
  send "event for a third, never-started session" '400 {"error":"UNKNOWN_SESSION"}' S-T09C 2 BILL_PAY 22:41 "$(x_bill 1 50)"
}

# =============================================================================
t10() {
  h "T10 default decision + hold capacity"
  start S-T10 "$ACC_A1_10K" "$RS_DEF_HOLD" 1 "start: default=HOLD, capacity 1/hour" "$ACK"
  ev "first unmatched event -> default HOLD" '200 HOLD ["NONE"] matched=[] actions=[] bal=9900' BILL_PAY "$(x_bill 1 100)"
  ev "second -> capacity gone" '200 APPROVE ["HOLD_CAPACITY_EXCEEDED"] matched=[] bal=9800' BILL_PAY "$(x_bill 1 100)"
  ru "update: default becomes DECLINE" RS_DEF_DECL
  ev "unmatched -> default DECLINE (no matched DECLINE rule, so no freeze)" '200 DECLINE ["NONE"] matched=[] actions=[] bal=9800' BILL_PAY "$(x_bill 1 100)"
  ev "salary is never run through rules" '200 APPROVE ["NONE"] matched=[] bal=10800' SALARY_CREDIT "$(x_sal 1 1000)"
  ev "transfer -> default DECLINE" '200 DECLINE ["NONE"] actions=[] bal=10800' TRANSFER "$(x_tr 1 500 X-9 null)"
  ev "more than the balance -> funds check wins over default" '200 DECLINE ["INSUFFICIENT_FUNDS"] matched=[] bal=10800' BILL_PAY "$(x_bill 1 10801)"
  ev "exactly the balance is allowed to reach the rules" '200 DECLINE ["NONE"] bal=10800' BILL_PAY "$(x_bill 1 10800)"

  start S-T10b "$ACC_A1_10K" "$RS_DEF_HOLD" 0 "start: capacity 0/hour" "$ACK"
  ev "HOLD with zero capacity -> APPROVE" '200 APPROVE ["HOLD_CAPACITY_EXCEEDED"] matched=[] bal=9900' BILL_PAY "$(x_bill 1 100)"
}

# =============================================================================
t11() {
  h "T11 facts: only ENABLED rules' features; new rule sees pre-update history"
  start S-T11 "$ACC_A1_10K" "$RS_E1" 5 "start (R-F1 enabled reads bills_20m; R-F2 DISABLED reads cashouts_10m)" "$ACK"
  evt 22:40 "bill 100" '200 APPROVE bal=9900 facts={"f.bills_20m":0}  (no f.cashouts_10m!)' BILL_PAY "$(x_bill 1 100)"
  evt 22:42 "cash-out 200" '200 APPROVE bal=9700 facts={"f.bills_20m":1}' MFS_CASHOUT "$(x_cash 1 200 AG-1)"
  rut 22:44 "RULES_UPDATE: now only cashouts_10m is read" RS_E2
  evt 22:45 "bill 100" '200 APPROVE bal=9600 facts={"f.cashouts_10m":1}  (cash-out happened BEFORE the rule existed; no f.bills_20m)' BILL_PAY "$(x_bill 1 100)"
  evt 22:46 "transfer to A-999 style unknown account is a 400, but frozen/insufficient events may omit facts:" '200 DECLINE ["INSUFFICIENT_FUNDS"] matched=[] facts omitted or {}' BILL_PAY "$(x_bill 1 99999)"
}

# =============================================================================
t12() {
  h "T12 numbers beyond 32 bits"
  start S-T12 "$ACC_A1_20B" "$RS_BIG" 5 "start (balance 20,000,000,000)" "$ACK"
  ev "amount 4294967296 (2^32) -> rule matches" '200 HOLD ["MULE_ACTIVITY"] matched=["R-BIG"] bal=15705032704' BILL_PAY "$(x_bill 1 4294967296)"
  ev "amount 4294967295 -> no match" '200 APPROVE ["NONE"] matched=[] bal=11410065409' BILL_PAY "$(x_bill 1 4294967295)"
}

# =============================================================================
t13() {
  h "T13 hold capacity is per Dhaka clock hour of the event ts (cap 1/hour, default HOLD)"
  start S-T13 "$ACC_A1_10K" "$RS_DEF_HOLD" 1 "start" "$ACK"
  evt 23:59:59 "23:59:59 -> HOLD #1 of hour 23" '200 HOLD bal=9900' BILL_PAY "$(x_bill 1 100)"
  evt 24:00:00 "00:00:00 -> hour 0 is fresh -> HOLD" '200 HOLD bal=9800' BILL_PAY "$(x_bill 1 100)"
  evt 24:59:59 "00:59:59 -> hour 0 used up" '200 APPROVE ["HOLD_CAPACITY_EXCEEDED"] bal=9700' BILL_PAY "$(x_bill 1 100)"
  evt 25:00:00 "01:00:00 -> hour 1 fresh -> HOLD" '200 HOLD bal=9600' BILL_PAY "$(x_bill 1 100)"
}

# =============================================================================
for t in t00 t01 t02 t03 t04 t05 t06 t07 t08 t09 t10 t11 t12 t13; do
  run "$t" && "$t"
done
echo; echo "done."

