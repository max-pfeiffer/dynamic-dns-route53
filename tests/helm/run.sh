#!/usr/bin/env bash
# Chart validation tests:
#   tests/helm/valid/*.yaml   must render; every "# expect: ..." line must appear in the output
#   tests/helm/invalid/*.yaml must fail, with the message from the file's "# expect: ..." line
# Exits non-zero on any unexpected result. Usage: tests/helm/run.sh [chart-dir]
set -uo pipefail

cd "$(dirname "$0")/../.."
chart="${1:-helm/dynamic-dns-route53}"
failures=0

for file in tests/helm/valid/*.yaml; do
  if output=$(helm template test "$chart" -f "$file" 2>&1); then
    missing=()
    while IFS= read -r expected; do
      [[ "$output" == *"$expected"* ]] || missing+=("$expected")
    done < <(sed -n 's/^# expect: //p' "$file")
    if ((${#missing[@]} > 0)); then
      echo "FAIL  valid    $file: rendered, but without:"
      printf '        %s\n' "${missing[@]}"
      failures=$((failures + 1))
    else
      echo "ok    valid    $file"
    fi
  else
    echo "FAIL  valid    $file: should render, but failed:"
    echo "$output" | sed 's/^/        /'
    failures=$((failures + 1))
  fi
done

for file in tests/helm/invalid/*.yaml; do
  expected=$(sed -n 's/^# expect: //p' "$file" | head -n 1)
  if [[ -z "$expected" ]]; then
    echo "FAIL  invalid  $file: missing '# expect: <message>' line"
    failures=$((failures + 1))
  elif output=$(helm template test "$chart" -f "$file" 2>&1); then
    echo "FAIL  invalid  $file: should fail, but rendered"
    failures=$((failures + 1))
  elif [[ "$output" != *"$expected"* ]]; then
    echo "FAIL  invalid  $file: failed, but without the expected message '$expected':"
    echo "$output" | sed 's/^/        /'
    failures=$((failures + 1))
  else
    echo "ok    invalid  $file"
  fi
done

if ((failures > 0)); then
  echo "$failures chart test(s) failed"
  exit 1
fi
echo "all chart tests passed"
