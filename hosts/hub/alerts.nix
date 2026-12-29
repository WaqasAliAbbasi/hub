# Alerts to your phone, through ntfy.sh: `hub-alert <title> <message>`. The deploy door
# sends one when an app's deploy fails, and stacks.nix when Traefik or Dozzle doesn't
# start.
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
  };
}
