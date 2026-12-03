#!/bin/bash
# Double-click this file to create the Claude sign-in token the agent uses.
# It runs "claude setup-token" using the Claude Code that comes with the Claude app,
# then asks you to paste the token and saves it into .env for you.
cd "$(dirname "$0")/.." || exit 1
CLAUDE=$(command -v claude)
if [ -z "$CLAUDE" ]; then
  CLAUDE=$(ls -d "$HOME/Library/Application Support/Claude/claude-code/"*/*/claude.app/Contents/MacOS/claude 2>/dev/null | tail -1)
fi
if [ -z "$CLAUDE" ]; then
  echo "Could not find Claude Code. Open the Claude app once, then try again."
  read -n 1 -s -r -p "Press any key to close."
  exit 1
fi
echo "A browser window will open. Sign in with your Northeastern Claude account and click Authorize."
echo "Then come back to THIS window."
echo
"$CLAUDE" setup-token
echo
echo "================================================================"
echo "Above is a long token starting with sk-ant-oat01-"
echo "It may run over two or three lines. Select ALL of it with your mouse,"
echo "from sk-ant to the very last character, and press Cmd + C."
echo "================================================================"
while true; do
  echo
  echo "Now press Cmd + V here, then Return. (What you paste stays hidden.)"
  read -r -s TOKEN
  TOKEN=$(printf '%s' "$TOKEN" | tr -d '[:space:]')
  case "$TOKEN" in
    sk-ant-oat01-*) ;;
    *) echo "That doesn't start with sk-ant-oat01-. Please copy it again."; continue ;;
  esac
  if [ ${#TOKEN} -lt 90 ]; then
    echo "That looks cut off (only ${#TOKEN} characters). Make sure you selected every line of it, then try again."
    continue
  fi
  break
done
TOKEN="$TOKEN" /usr/bin/python3 - <<'EOF'
import os
p = ".env"
lines = open(p).read().split("\n") if os.path.exists(p) else []
key = "CLAUDE_CODE_OAUTH_TOKEN="
new = key + os.environ["TOKEN"]
lines = [new if l.startswith(key) else l for l in lines]
if new not in lines:
    lines.append(new)
open(p, "w").write("\n".join(lines))
EOF
echo
echo "Saved into .env. You can close this window and tell Claude Code: \"Claude token is in\"."
read -n 1 -s -r -p "Press any key to close this window."
