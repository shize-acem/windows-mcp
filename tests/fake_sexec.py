"""Stand-in for Bitvise sexec in tests: replays a typical cluster login (passphrase, Duo prompt that is not
flushed until answered, a few seconds for the phone approval), then prints the ready marker and hands its input
to a local Git Bash, like `echo MARK; exec bash -s` on the server. Records every login answer it received."""
import os
import subprocess
import sys
import time

MARK = sys.argv[1]
GIT_BASH = r"C:\Program Files\Git\bin\bash.exe"
log = open(os.environ["PMCP_FAKE_LOG"], "w", encoding="utf-8")
err = sys.stderr


def say(s, flush=True):
    err.write(s)
    if flush:
        err.flush()


say("Bitvise SSH Client 9.66 - sexec\r\nConnecting to SSH server cluster.example.edu:22.\r\nConnection established.\r\n"
    "The client key 'Global 2' has been accepted.\r\n\r\nMethod: publickey - Global 2. Press [Esc] for more authentication choices.\r\n")
say("Passphrase: ", flush=False)                      # Bitvise does not flush the prompt itself
log.write("passphrase=" + sys.stdin.readline().strip() + "\n"); log.flush()
time.sleep(1.5)                                       # any extra input sent now would be read as the next answer
say("\r\nMethod: keyboard-interactive. Press [Esc] for more authentication choices.\r\n"
    "Duo two-factor login for someone Enter a passcode or select one of the following options: 1. Duo Push 2. Phone call "
    "Passcode or option (1-2)\r\n")
say(":", flush=False)
log.write("duo=" + sys.stdin.readline().strip() + "\n"); log.flush()
time.sleep(5)                                         # the person approves on the phone
say("\r\nAuthentication completed.\r\n")
sys.stdout.write(MARK + "\n"); sys.stdout.flush()
p = subprocess.Popen([GIT_BASH, "--noprofile", "--norc", "-s"], stdin=sys.stdin, stdout=sys.stdout, stderr=sys.stderr)
sys.exit(p.wait())
