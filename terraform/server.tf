# The hub box: one server, on Primary IPs that outlive it, so deleting and rebuilding
# the box (docs/disaster-recovery.md) keeps the same addresses and DNS never changes.
#
# Only the server is set here. Its OS is installed over the starting image
# (bin/install-box) and from then on it updates itself from this repo.

resource "hcloud_ssh_key" "admin_ed25519" {
  name = "hub-admin-ed25519"
  # The key root trusts on the box. Here it's only for the first login, before the
  # box's own OS is installed.
  public_key = file("${path.module}/../hosts/hub/keys/admin.pub")
}

resource "hcloud_firewall" "hub" {
  name = "hub"

  # Inbound only — no `out` rules means outbound stays unrestricted (image pulls, ACME, backups).
  rule {
    direction  = "in"
    protocol   = "tcp"
    port       = "22"
    source_ips = var.ssh_allowed_ips
  }

  rule {
    direction  = "in"
    protocol   = "tcp"
    port       = "80"
    source_ips = ["0.0.0.0/0", "::/0"]
  }

  rule {
    direction  = "in"
    protocol   = "tcp"
    port       = "443"
    source_ips = ["0.0.0.0/0", "::/0"]
  }

  # ICMP so the box is pingable.
  rule {
    direction  = "in"
    protocol   = "icmp"
    source_ips = ["0.0.0.0/0", "::/0"]
  }
}

resource "hcloud_primary_ip" "hub_v4" {
  name        = "hub-v4"
  type        = "ipv4"
  location    = "fsn1"
  auto_delete = false
  # Releasing one means new DNS everywhere and waiting out caches: make it two steps.
  delete_protection = true
  labels = {
    role = "hub"
  }
}

resource "hcloud_primary_ip" "hub_v6" {
  name              = "hub-v6"
  type              = "ipv6"
  location          = "fsn1"
  auto_delete       = false
  delete_protection = true
  labels = {
    role = "hub"
  }
}

# The addresses everything points at: the wildcard, StudentBase, oalevelnotes, ssh.
locals {
  hub_ipv4 = hcloud_primary_ip.hub_v4.ip_address
  # A Primary IPv6 is a /64; the box takes ::1.
  hub_ipv6 = cidrhost(hcloud_primary_ip.hub_v6.ip_network, 1)
}

resource "hcloud_server" "hub" {
  name = "hub"
  # Only a starting point: the box's own OS is installed over it.
  image = "ubuntu-26.04"
  # 4 vCPU / 8 GB.
  server_type  = "cx33"
  location     = "fsn1"
  ssh_keys     = [hcloud_ssh_key.admin_ed25519.id]
  firewall_ids = [hcloud_firewall.hub.id]

  public_net {
    ipv4_enabled = true
    ipv4         = hcloud_primary_ip.hub_v4.id
    ipv6_enabled = true
    ipv6         = hcloud_primary_ip.hub_v6.id
  }

  labels = {
    role = "hub"
  }

  lifecycle {
    # Neither matters once the box's own OS is installed: it has its own keys, and
    # the image only ever existed to be replaced.
    ignore_changes = [image, ssh_keys]
    # No prevent_destroy: deleting the box and rebuilding it from nothing is how it's
    # tested and moved. The Primary IPs stay either way.
  }
}
