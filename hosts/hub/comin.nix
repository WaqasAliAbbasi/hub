# comin: the box pulls this repo's main and switches to it. This is how host
# changes deploy; nothing pushes into the box for them.
#
# A commit on main runs as root here, so comin only deploys one that is signed, by:
#   - you (your SSH key, the one in keys/admin.pub that also logs in as root), or
#   - GitHub (its web-flow key), so PRs merged in GitHub's UI deploy too. That makes
#     this as strong as write access to the repo through GitHub, plus branch
#     protection on main (no force pushes or deletion, signed commits only).
# It also refuses a main that isn't a fast-forward of what it last deployed, so an
# old signed commit can't be pushed back to roll the box back.
#
# A `testing-hub` branch on top of main is deployed with `switch-to-configuration
# test` (not made the boot default), under the same signature rule.
{ lib, pkgs, ... }:

let
  # ssh-keygen's allowed-signers format: who, for what, which key.
  allowedSigners = pkgs.writeText "comin-allowed-signers" ''
    me@waqasali.dev namespaces="git" ${lib.fileContents ./keys/admin.pub}
  '';
in
{
  services.comin = {
    enable = true;
    remotes = [
      {
        name = "origin";
        url = "https://github.com/WaqasAliAbbasi/hub.git";
        branches.main.name = "main";
      }
    ];
    sshAllowedSignersPath = "${allowedSigners}";
    # GitHub's current web-flow key (B5690EEEBB952194), exported from
    # https://github.com/web-flow.gpg without the key there that expired in 2024.
    gpgPublicKeyPaths = [ "${./keys/github-web-flow.gpg}" ];
    # Its Prometheus metrics: nothing scrapes them yet, and containers shouldn't reach
    # them over the Docker bridge.
    exporter.listen_address = "127.0.0.1";
  };
}
