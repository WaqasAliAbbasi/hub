# Alerts to your phone, through ntfy.sh: `hub-alert <title> <message>`. The deploy door
# sends one when an app's deploy fails, stacks.nix when Traefik or Dozzle doesn't start,
# and hub-watch, below, when backups fail or the box stops following hub's main.
#
# The topic's name is the only credential (anyone who knows it can read and send), so
# it's random and encrypted: `sops -d hosts/hub/alerts.enc.yaml` prints it, to subscribe
# in the ntfy app. Messages pass through ntfy.sh: never put logs or secrets in one.
{
  config,
  lib,
  pkgs,
  ...
}:

{
  options.hub.alert = lib.mkOption {
    type = lib.types.package;
    readOnly = true;
    description = "The hub-alert command.";
  };

  config = {
    sops.secrets.ntfy_topic.sopsFile = ./alerts.enc.yaml;

    # The topic goes in the body, not the URL, so it isn't in curl's arguments.
    hub.alert = pkgs.writeShellApplication {
      name = "hub-alert";
      runtimeInputs = [
        pkgs.curl
        pkgs.jq
      ];
      text = ''
        jq -n --rawfile topic ${config.sops.secrets.ntfy_topic.path} --arg title "$1" --arg message "$2" \
          '{topic: ($topic | rtrimstr("\n")), title: $title, message: $message, priority: 4}' |
          curl -fsS --max-time 15 --retry 2 -o /dev/null --data-binary @- https://ntfy.sh
      '';
    };
    environment.systemPackages = [ config.hub.alert ];

    systemd.services.hub-watch = {
      description = "Alert if backups fail or this box isn't running hub's main";
      wants = [ "network-online.target" ];
      after = [ "network-online.target" ];
      # As the backup: not on a fresh box that is still restoring.
      unitConfig.ConditionPathExists = "/srv/.restored";
      serviceConfig = {
        Type = "oneshot";
        StateDirectory = "hub-watch";
        TimeoutStartSec = "5min";
        ExecStart = lib.getExe (
          pkgs.writeShellApplication {
            name = "hub-watch";
            runtimeInputs = [
              config.hub.alert
              config.services.comin.package
              config.systemd.package
              pkgs.coreutils
              pkgs.git
              pkgs.jq
            ];
            text = builtins.readFile ./watch.sh;
          }
        );
      };
    };
    systemd.timers.hub-watch = {
      wantedBy = [ "timers.target" ];
      # Between backups, which start in the first five minutes of the hour: a running
      # unit doesn't count as failed.
      timerConfig.OnCalendar = "*:30";
    };
  };
}
