# CLAUDE.md

## AWS safety rules

- AWS work happens only in the **Assembly Required** account (429427432916), Region
  `ap-south-1` (Mumbai). Check the account with `aws sts get-caller-identity` before
  any change.
- Never touch the **Management Account** (340801840325) or the Identity Delegated
  Admin account (121728643975).
- Lightsail instance **`algo-server`** (ap-south-1) runs live trading. Never stop,
  reboot, resize, delete or snapshot-restore it, and never detach or release its static
  IP, without asking first and waiting for a clear "yes".
- The static IP is registered with the broker (Flattrade). Anything that would change
  the server's public IPv4 address needs the same explicit "yes" first.
- Never open port 8600 (dashboard) or any port other than SSH (22) in the Lightsail
  firewall. The dashboard is reached only through Tailscale or an SSH tunnel.
- Before creating anything that costs money, state the estimated monthly cost and wait
  for approval.
- Never put AWS keys, broker keys or other secrets in the repository, chat or
  commit messages.
