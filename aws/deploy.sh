#!/usr/bin/env bash
# aws/deploy.sh — create/update the Jaw Crusher AI cloud with the AWS CLI.
# Optional: the same result as the console steps in aws/README.md.
#
#   export AWS_REGION=ap-southeast-2          # Sydney, as in the stock guide
#   export WRITE_TOKEN=... READ_TOKEN=...     # from AWS_TOKENS.txt, never commit
#   export BUDGET_EMAIL=you@example.com       # optional cost alert
#   bash aws/deploy.sh
set -euo pipefail
cd "$(dirname "$0")"

: "${AWS_REGION:=ap-southeast-2}"
: "${WRITE_TOKEN:?set WRITE_TOKEN}"
: "${READ_TOKEN:?set READ_TOKEN}"
STACK="${STACK:-crusher-sync}"

aws cloudformation deploy --region "$AWS_REGION" --stack-name "$STACK" \
  --template-file template.yaml --capabilities CAPABILITY_NAMED_IAM \
  --parameter-overrides WriteToken="$WRITE_TOKEN" ReadToken="$READ_TOKEN" \
    AllowedSites="${ALLOWED_SITES:-}" CorsOrigin="${CORS_ORIGIN:-*}" \
    BudgetEmail="${BUDGET_EMAIL:-}"

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
cp lambda_function.py "$tmp/"
(cd "$tmp" && python3 -m zipfile -c function.zip lambda_function.py)
aws lambda update-function-code --region "$AWS_REGION" --function-name CrusherSync \
  --zip-file "fileb://$tmp/function.zip" >/dev/null

url="$(aws cloudformation describe-stacks --region "$AWS_REGION" --stack-name "$STACK" \
  --query "Stacks[0].Outputs[?OutputKey=='ApiUrl'].OutputValue" --output text)"
echo "Done. AWS_API_URL=$url"
