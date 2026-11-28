# The deploy door: how an app's CI deploys onto this box without holding a key to it.
#
#   app CI ── opkssh login github ── ssh <app>@hub < bundle.tar
#                                         │ sshd: key must be vouched for by GitHub as
#                                         │ that app's repo (opkssh verify), no shell,
#                                         │ no forwarding, forced command:
#                                         └─ sudo hub-deploy <app>   (hub_deploy.py)
#
# The apps are listed in ../apps.nix.
{
  config,
  lib,
  pkgs,
  ...
}:

let
  apps = import ../apps.nix;
  docker = config.virtualisation.docker.package;
  github = "https://token.actions.githubusercontent.com";
  # WaqasAliAbbasi's numeric id, which every app repo's `sub` carries.
  githubOwnerId = 12442986;

  # nixpkgs 26.11 has 0.17.0 (26.05 had 0.14.0); GitHub Actions support and the
  # permission checks on /etc/opk have moved on since. Drop this once nixpkgs has
  # 0.20.0 or later.
  opkssh = pkgs.opkssh.overrideAttrs (_: rec {
    version = "0.20.0";
    src = pkgs.fetchFromGitHub {
      owner = "openpubkey";
      repo = "opkssh";
      tag = "v${version}";
      hash = "sha256-omwwWKLu3HwOAvdTmzfQyuHgDiatR9Bvh6u6dP8MmKA=";
    };
    vendorHash = "sha256-EHT04zE9+z2I7CQ3bqIjNfnHOGW9kNJgKT1FkElUxtE=";
    ldflags = [ "-X main.Version=${version}" ];
    # These put an ssh-agent socket under the sandbox's long temp path, past the
    # 108-byte limit on unix socket paths (`bind: invalid argument`). They test the
    # client's agent handling, which the box never uses; the rest of the suite runs.
    checkFlags = [
      "-skip=^(${
        lib.concatStringsSep "|" [
          "TestAddCertToAgent"
          "TestAddCertToAgentWarnings"
          "TestFindOpkSSHCertsSortedAcrossDirs"
          "TestLoginAddsToAgentOnlyWhenEnabled"
          "TestLoginWithRefreshUpdatesAgent"
          "TestResolveAgentLifetimeSecs"
          "TestRunDiscovery"
          "TestRunDiscoveryNoHomeDir"
        ]
      })$"
    ];
  });

  python = pkgs.python3.withPackages (ps: [ ps.pyyaml ]);

  hubDeployConfig = pkgs.writeText "hub-deploy.json" (
    builtins.toJSON {
      apps = lib.mapAttrs (name: app: {
        user = name;
        inherit (app) hosts;
        images = app.images or [ "ghcr.io/waqasaliabbasi/${name}" ];
        preDeploy = app.preDeploy or null;
      }) apps;
      docker = lib.getExe docker;
      sops = lib.getExe pkgs.sops;
      restic = lib.getExe pkgs.restic;
      backupEnv = config.sops.secrets.backup_env.path;
      hubKey = config.sops.secrets.hub_age_key.path;
      srv = "/srv";
      dataUid = config.users.users.apps.uid;
      dataGid = config.users.groups.apps.gid;
      lockDir = "/run/hub-deploy";
      # Where Traefik's file provider reads (hosts/hub/stacks.nix).
      routesDir = config.systemd.services.stack-traefik.environment.DYNAMIC_DIR;
      dockerConfig = "/var/lib/hub-deploy/docker";
    }
  );

  # Only the code and its tests: nothing else in this directory is read.
  src = lib.fileset.toSource {
    root = ./.;
    fileset = lib.fileset.unions [
      ./hub_deploy.py
      ./test_hub_deploy.py
      ./testdata
    ];
  };

  # The policy tests, against the real `docker compose config`. A system check, so
  # the system doesn't build (locally or in CI) while one fails.
  tests = pkgs.runCommand "hub-deploy-tests" { nativeBuildInputs = [ python ]; } ''
    cp -r ${src}/. .
    HOME=$TMPDIR DOCKER=${lib.getExe docker} python3 -m unittest -v test_hub_deploy
    touch $out
  '';

  # -I: isolated mode, so nothing in the environment or the working directory
  # changes what Python loads. It runs as root.
  hubDeploy = pkgs.runCommand "hub-deploy" { } ''
    mkdir -p $out/bin
    # Into a file of its own first: `substitute` reopens its output, so writing it
    # to /dev/stdout here truncated away the #! line echoed just before.
    substitute ${src}/hub_deploy.py hub_deploy.py --replace-fail '@config@' '${hubDeployConfig}'
    { echo '#!${python}/bin/python3 -I'; cat hub_deploy.py; } > $out/bin/hub-deploy
    chmod +x $out/bin/hub-deploy

    # The policy tests import the module; this runs the command as systemd and sudo
    # do. With no arguments it prints its usage and exits 2.
    status=0
    $out/bin/hub-deploy > usage 2>&1 || status=$?
    if [ "$status" -ne 2 ] || ! grep -q 'hub-deploy <app>' usage; then
      echo "hub-deploy doesn't run (exit $status):" >&2; cat usage >&2; exit 1
    fi
  '';

  forcedCommand = name: "/run/wrappers/bin/sudo -n ${hubDeploy}/bin/hub-deploy ${name}";
in
{
  system.checks = [ tests ];

  # hub-deploy builds network aliases and Traefik router names as
  # `<app>--<service>`, which only stay unique while no name holds a `--`.
  #
  # An app's name is its compose project. `platform` (stacks/traefik) and `dozzle` are
  # the platform's: Traefik's Docker provider routes by labels only for those projects
  # (traefik.yml, constraints), so an app named after one would have its image's labels
  # become routes, and its volumes would be the platform's (`platform_acme` holds the
  # certificates' keys).
  assertions = [
    {
      assertion = lib.all (name: builtins.match "[a-z0-9]+(-[a-z0-9]+)*" name != null) (
        lib.attrNames apps
      );
      message = "apps.nix: app names are lowercase letters and digits, joined by single dashes";
    }
    {
      assertion = !lib.any (name: lib.elem name [ "platform" "dozzle" ]) (lib.attrNames apps);
      message = "apps.nix: `platform` and `dozzle` are the platform stacks' compose projects, not app names";
    }
  ];
  environment.systemPackages = [ hubDeploy ];

  # Each app's edge network (hub_deploy.py, edge_network): its routed services and
  # Traefik, which joins every one (stacks.nix), and nothing else. --internal, so it
  # is no way out; the app's own network is. An app's network outlives its removal
  # from apps.nix, which is harmless: nothing joins it.
  systemd.services.docker-networks.script = lib.mkAfter (
    lib.concatMapStrings (name: ''
      docker network inspect edge-${name} >/dev/null 2>&1 || docker network create --internal edge-${name}
    '') (lib.attrNames apps)
  );

  # One login per app. Not in `docker`, no password, no keys of its own: the only way
  # in is a key opkssh verifies, and the only thing it can run is its forced command.
  # A shell is still needed, because sshd runs the forced command through it.
  users.groups.door.gid = 2100;
  users.users =
    lib.mapAttrs (name: app: {
      inherit (app) uid;
      group = "door";
      isSystemUser = true;
      description = "Deploys ${app.repo} (hub-deploy ${name})";
      home = "/var/empty";
      shell = pkgs.bashInteractive;
    }) apps
    // {
      opksshuser.uid = 2000;
    };

  security.sudo.extraRules = lib.mapAttrsToList (name: _: {
    users = [ name ];
    runAs = "root";
    # The exact command line: no other argument, so no other app.
    commands = [
      {
        command = "${hubDeploy}/bin/hub-deploy ${name}";
        options = [ "NOPASSWD" ];
      }
    ];
  }) apps;

  services.opkssh = {
    enable = true;
    package = opkssh;
    # GitHub Actions only. The module's defaults also trust Google and Microsoft
    # logins, which nothing here uses.
    providers = lib.mkForce {
      github = {
        issuer = github;
        clientId = "github";
        lifetime = "oidc"; # the key dies with the job's token
      };
    };
    # The token's `sub` for a job in the repo's `production` environment, which each
    # repo restricts to `main` (so no other branch's workflow can claim it).
    authorizations = lib.mapAttrsToList (name: app: {
      user = name;
      # GitHub's `sub` names the owner and repo with their numeric ids, e.g.
      # repo:WaqasAliAbbasi@12442986/woodshed@1358282311:environment:production, so a
      # renamed or re-created repo of the same name can't inherit the login.
      principal =
        let
          owner = builtins.head (lib.splitString "/" app.repo);
          name = lib.last (lib.splitString "/" app.repo);
        in
        "repo:${owner}@${toString githubOwnerId}/${name}@${toString app.repoId}:environment:production";
      issuer = github;
    }) apps;
  };
  # opkssh requires root:opksshuser 0640. The module makes opksshuser the owner,
  # which would let a compromised `opkssh verify` (it runs as opksshuser, on input
  # from the network) rewrite who may log in as which app.
  environment.etc."opk/providers".user = lib.mkForce "root";
  environment.etc."opk/auth_id".user = lib.mkForce "root";
  users.groups.opksshuser.gid = 2000;

  # The module asks sshd to consult opkssh for every login, root's included. Only
  # the app logins need it, so it's set in their Match block below instead.
  services.openssh.authorizedKeysCommand = lib.mkForce "none";
  services.openssh.extraConfig = lib.concatStrings (
    lib.mapAttrsToList (name: _: ''
      Match User ${name}
        AuthorizedKeysFile none
        AuthorizedKeysCommand /run/wrappers/bin/opkssh verify %u %k %t
        AuthorizedKeysCommandUser opksshuser
        ForceCommand ${forcedCommand name}
        DisableForwarding yes
        PermitTTY no
        PermitUserRC no
        PermitTunnel no
    '') apps
  );

  # Pulls of the apps' private images (ghcr.io/waqasaliabbasi/*). A classic token
  # with only `read:packages`, since GHCR doesn't take fine-grained ones. It lives
  # on the box rather than arriving with each deploy, so a rebuilt box can redeploy
  # every app by itself. It can read every app's package, so hub-deploy lets each app
  # name only its own (apps.nix `images`).
  sops.secrets.ghcr_token.restartUnits = [ "ghcr-auth.service" ];

  # Writes the Docker credentials hub-deploy uses (its DOCKER_CONFIG) straight from
  # the secret: no daemon or network needed, unlike `docker login`.
  systemd.services.ghcr-auth = {
    description = "Docker credentials for pulling app images from ghcr.io";
    wantedBy = [ "multi-user.target" ];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
      UMask = "0077";
    };
    path = [ pkgs.coreutils ];
    script = ''
      auth=$(printf 'WaqasAliAbbasi:%s' "$(cat ${config.sops.secrets.ghcr_token.path})" | base64 -w0)
      printf '{"auths":{"ghcr.io":{"auth":"%s"}}}\n' "$auth" > /var/lib/hub-deploy/docker/config.json.new
      mv /var/lib/hub-deploy/docker/config.json.new /var/lib/hub-deploy/docker/config.json
    '';
  };

  # A fresh box rebuilds itself (docs/design.md, "A fresh box"): data
  # from restic, then every app's kept release through the door. Each runs once,
  # leaving a marker in /srv; if one fails, the next boot carries on from there.
  systemd.services.hub-restore = {
    description = "Restore every app's data from restic (a fresh box, once)";
    wantedBy = [ "multi-user.target" ];
    # Docker: each Postgres is rebuilt from its dump in a throwaway container.
    wants = [
      "network-online.target"
      "docker.service"
    ];
    after = [
      "network-online.target"
      "docker.service"
    ];
    unitConfig.ConditionPathExists = "!/srv/.restored";
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
      ExecStart = "${hubDeploy}/bin/hub-deploy --restore";
      TimeoutStartSec = "2h";
    };
  };
  systemd.services.hub-redeploy = {
    description = "Redeploy every app's kept release (a fresh box, once)";
    wantedBy = [ "multi-user.target" ];
    # Not before the data is back: an app started on an empty ./data initialises
    # a new, empty database there.
    requires = [ "hub-restore.service" ];
    wants = [
      "docker.service"
      "stack-traefik.service"
      "ghcr-auth.service"
    ];
    after = [
      "hub-restore.service"
      "docker.service"
      "docker-networks.service"
      "stack-traefik.service"
      "ghcr-auth.service"
    ];
    unitConfig.ConditionPathExists = [
      "/srv/.restored"
      "!/srv/.redeployed"
    ];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
      ExecStart = "${hubDeploy}/bin/hub-deploy --redeploy";
      TimeoutStartSec = "1h";
    };
  };

  systemd.tmpfiles.rules = [
    "d /run/hub-deploy 0700 root root -"
    "d /var/lib/hub-deploy 0700 root root -"
    "d /var/lib/hub-deploy/docker 0700 root root -"
    "f /var/log/opkssh.log 0660 root opksshuser -"
  ];
}
