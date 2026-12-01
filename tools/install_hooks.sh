#!/usr/bin/env bash
# Installs tools/check_private.sh as this repo's pre-commit and pre-push hooks. Run once per clone.
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
hooks=$(git rev-parse --git-path hooks)
mkdir -p "$hooks"
printf '#!/bin/sh\nexec tools/check_private.sh staged\n' > "$hooks/pre-commit"
printf '#!/bin/sh\nexec tools/check_private.sh push\n' > "$hooks/pre-push"
chmod +x "$hooks/pre-commit" "$hooks/pre-push"
echo "installed: pre-commit and pre-push check for private values (training/cloud/setup/site.env)"
