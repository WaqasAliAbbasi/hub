# The apps the deploy door lets in (docs/nixos-migration.md, "The deploy door").
# Registering one is an entry here. It gets a login named after it that only its
# repo's `production` environment can use (GitHub vouches for that, via opkssh),
# and that login can only run `hub-deploy <name>`.
#
#   repo       owner/name on GitHub
#   repoId     its numeric id (`gh api repos/<repo> --jq .id`): GitHub's OIDC `sub` carries it
#   uid        the login's uid; pinned, and never reused for another app
#   hosts      the hostnames its Traefik routers may answer for
#   preDeploy  a compose service run to completion before `up -d` (a migration),
#              while the current release serves; it must be behind a profile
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

  # An upstream image, deployed from this repo (projects/freshrss).
  freshrss = {
    repo = "WaqasAliAbbasi/hub";
    repoId = 957388188;
    uid = 2104;
    hosts = [ "read.waqasali.dev" ];
  };
}
