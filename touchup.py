#!/usr/bin/python3
# ^ The "shebang" line: when you run ./touchup.py, macOS uses this interpreter.
#   /usr/bin/python3 is the Python that ships with macOS, so nothing to install.
"""Polish a rough email draft with Claude.

Reads text on stdin, writes the polished version to stdout. If anything goes
wrong it writes the ORIGINAL text back unchanged (so a macOS Quick Action set to
"Output replaces selected text" never wipes your draft) and shows a notification.

Usage:
    echo "hey thanks for reaching out, im interested" | ./touchup.py
"""

# Only standard-library modules, so the script runs on a stock Mac with no pip.
import json                # build the request body / parse the response
import os                  # environment variables and file paths
import subprocess          # run macOS command-line tools (security, osascript)
import sys                 # stdin / stdout / stderr and exit codes
import urllib.error        # HTTPError, raised on 4xx/5xx responses
import urllib.request      # make the HTTPS call to the API

# --- Settings -----------------------------------------------------------------

# Which Claude model to use. Haiku is the fastest/cheapest tier, which is
# plenty for rewording a short email. Swap to "claude-sonnet-5-5" for higher quality.
MODEL = "claude-haiku-5-5"

# The name the API key is stored under in the macOS Keychain
# (see `security add-generic-password -s touchup-anthropic ...` in the README).
KEYCHAIN_SERVICE = "touchup-anthropic"

# Anthropic's Messages API endpoint: you send a conversation, it sends back a reply.
API_URL = "https://api.anthropic.com/v1/messages"

# prompt.txt lives next to this script. realpath() resolves symlinks and
# dirname() strips the filename, so this works no matter which folder the
# script is launched from (Automator runs it from somewhere else entirely).
PROMPT_FILE = os.path.join(os.path.dirname(os.path.realpath(__file__)), "prompt.txt")


def get_api_key():
    """Return the Anthropic API key, preferring an env var over the Keychain."""
    # 1) An ANTHROPIC_API_KEY environment variable wins if set. Handy for
    #    testing a different key without touching the Keychain.
    key = os.environ.get("ANTHROPIC_API_KEY")
    if key:
        return key

    # 2) Otherwise ask the Keychain. `security find-generic-password -s NAME -w`
    #    prints just the stored secret ("-w" = print the password only).
    #    capture_output=True collects its output instead of printing it;
    #    text=True gives us a str instead of bytes.
    result = subprocess.run(
        ["/usr/bin/security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-w"],
        capture_output=True,
        text=True,
    )
    # A non-zero return code means the item wasn't found (or access was denied).
    if result.returncode != 0:
        raise RuntimeError(
            "No API key found. Run: security add-generic-password -s %s -a \"$USER\" -w"
            % KEYCHAIN_SERVICE
        )
    # .strip() removes the trailing newline `security` prints after the key.
    return result.stdout.strip()


def polish(text):
    """Send `text` to Claude with the instructions in prompt.txt; return the rewrite."""
    # The "system" prompt holds the standing instructions (tone, rules, output
    # format). Keeping it in a separate file means you can tweak the tone
    # without touching code.
    with open(PROMPT_FILE, encoding="utf-8") as f:
        system_prompt = f.read().strip()

    # The request body, in the shape the Messages API expects:
    #   model      - which Claude model
    #   max_tokens - upper limit on reply length (2048 tokens ≈ 1500 words, plenty)
    #   system     - instructions that frame the whole conversation
    #   messages   - the conversation; here, one user turn containing your draft
    # json.dumps turns the dict into a JSON string; .encode turns it into bytes,
    # which is what urllib sends over the network.
    body = json.dumps({
        "model": MODEL,
        "max_tokens": 2048,
        "system": system_prompt,
        "messages": [{"role": "user", "content": text}],
    }).encode("utf-8")

    # Build the HTTP POST. The API requires three headers:
    #   x-api-key         - authenticates you (and is how usage is billed)
    #   anthropic-version - pins the API format so future changes don't break this
    #   content-type      - tells the server the body is JSON
    request = urllib.request.Request(API_URL, data=body, method="POST", headers={
        "x-api-key": get_api_key(),
        "anthropic-version": "2023-06-01",
        "content-type": "application/json",
    })

    # Send it. timeout=60 means we give up after a minute instead of hanging forever.
    # The `with` block closes the network connection when we're done.
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            data = json.load(response)  # parse the JSON reply into a dict
    except urllib.error.HTTPError as e:
        # The server answered with an error code (401 = bad key, 429 = rate
        # limited, 529 = overloaded, ...). Its body explains why, so include
        # the first 200 characters in our error message.
        detail = e.read().decode("utf-8", "replace")
        raise RuntimeError("API error %s: %s" % (e.code, detail[:200]))

    # A successful reply looks roughly like:
    #   {"content": [{"type": "text", "text": "Hi, thanks for reaching out..."}], ...}
    # "content" is a list of blocks; join the text of every text block
    # (normally there's exactly one) and trim surrounding whitespace.
    result = "".join(b["text"] for b in data["content"] if b["type"] == "text").strip()

    # Never return an empty string: in the Quick Action that would replace your
    # selected draft with nothing. Raising here triggers the safe fallback in main().
    if not result:
        raise RuntimeError("Model returned an empty response")
    return result


def notify(message):
    """Show a macOS notification banner (top-right of the screen)."""
    # osascript runs AppleScript from the command line. json.dumps wraps the
    # message in double quotes and escapes any quotes inside it, which also
    # happens to be valid AppleScript string syntax.
    script = 'display notification %s with title "Touch Up"' % json.dumps(message)
    subprocess.run(["/usr/bin/osascript", "-e", script], capture_output=True)


def main():
    # Read everything piped in. In the Quick Action, Automator pipes in
    # whatever text you had selected.
    text = sys.stdin.read()

    # Nothing (or only whitespace) selected: do nothing and skip the API call.
    if not text.strip():
        return

    try:
        # Happy path: whatever we print to stdout becomes the replacement text.
        sys.stdout.write(polish(text))
    except Exception as e:
        # Safety net: on ANY failure (no internet, bad key, timeout...) print the
        # original text back so the selection is "replaced" with itself,
        # i.e. left unchanged. Then tell the user what went wrong.
        sys.stdout.write(text)
        notify(str(e))
        # stderr is shown in the terminal when testing by hand, but it never
        # ends up in your email.
        print("touchup: %s" % e, file=sys.stderr)
        # Non-zero exit = "failed". The Automator script adds `|| true` so this
        # doesn't also pop up an Automator error dialog.
        sys.exit(1)


# This block runs only when the file is executed directly (./touchup.py),
# not when another Python file imports it.
if __name__ == "__main__":
    main()
