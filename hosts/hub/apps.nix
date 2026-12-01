# The apps the deploy door lets in (docs/design.md, "The deploy door").
# Registering one is an entry here. It gets a login named after it that only its
# repo's `production` environment can use (GitHub vouches for that, via opkssh),
# and that login can only run `hub-deploy <name>`.
#
#   repo       owner/name on GitHub
#   repoId     its numeric id (`gh api repos/<repo> --jq .id`): GitHub's OIDC `sub` carries it
#   uid        the login's uid; pinned, and never reused for another app
#   hosts      the hostnames its Traefik routers may answer for
#   images     the ghcr.io repositories its services may run (default: just
#              ghcr.io/waqasaliabbasi/<name>). The box's GHCR token reads every private
#              package, so this keeps an app to its own; other registries are pulled
#              anonymously and aren't limited
#   preDeploy  a compose service run to completion before `up -d` (a migration),
#              while the current release serves; it must be behind a profile
#
# Each app also gets `edge-<name>`, a network only its routed services and Traefik
# join (door/default.nix, stacks.nix).
{
  studentbase = {
    repo = "WaqasAliAbbasi/StudentBase";
    repoId = 165431506;
    uid = 2101;
    hosts = [
      "studentbase.app"
      "www.studentbase.app"
      "api.studentbase.app"
    ];
    preDeploy = "migrate";
  };

  life = {
    repo = "WaqasAliAbbasi/life";
    repoId = 1423957992;
    uid = 2102;
    hosts = [ "life.waqasali.dev" ];
  };

  woodshed = {
    repo = "WaqasAliAbbasi/woodshed";
    repoId = 1358282311;
    uid = 2103;
    hosts = [ "woodshed.waqasali.dev" ];
  };

  warden = {
    repo = "WaqasAliAbbasi/warden";
    repoId = 1479281655;
    uid = 2105;
    hosts = [ "warden.waqasali.dev" ];
  };

  mailbox = {
    repo = "WaqasAliAbbasi/mailbox";
    repoId = 1479986314;
    uid = 2106;
    hosts = [ "mailbox.waqasali.dev" ];
  };

  # An upstream image, deployed from this repo (projects/freshrss).
  freshrss = {
    repo = "WaqasAliAbbasi/hub";
    repoId = 957388188;
    uid = 2104;
    hosts = [ "read.waqasali.dev" ];
  };
}
