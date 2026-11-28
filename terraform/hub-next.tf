# The box that replaces `hub` (server.tf), built alongside it and moved to once it
# has been rehearsed. When the old one is removed, this becomes `hub`.
#
# Its addresses are Primary IPs, not the server's own: they outlive any one server,
# so deleting and rebuilding the box keeps the same IPs and DNS never changes. At
# cutover the wildcard and StudentBase records move to them, once.

resource "hcloud_ssh_key" "admin_ed25519" {
  name = "hub-admin-ed25519"
  # The key root trusts on both boxes. Here it's only for the first login, before
  # the box's own OS is installed.
  public_key = file("${path.module}/../hosts/hub/keys/admin.pub")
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

resource "hcloud_server" "hub_next" {
  name = "hub-next"
  # Only a starting point: the box's own OS is installed over it.
  image = "ubuntu-26.04"
  # Same as the old box: 4 vCPU / 8 GB.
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
    # No prevent_destroy, unlike the old box: deleting this one and rebuilding it
    # from nothing is part of rehearsing it. The Primary IPs stay either way.
  }
}

# Where deploys reach the box. Named, so it beats the wildcard, which keeps
# pointing at the old box until cutover.
resource "digitalocean_record" "ssh" {
  domain = data.digitalocean_domain.main.id
  type   = "A"
  name   = "ssh"
  value  = hcloud_primary_ip.hub_v4.ip_address
  ttl    = 300
}

resource "digitalocean_record" "ssh_v6" {
  domain = data.digitalocean_domain.main.id
  type   = "AAAA"
  name   = "ssh"
  # A Primary IPv6 is a /64; the box takes ::1.
  value = cidrhost(hcloud_primary_ip.hub_v6.ip_network, 1)
  ttl   = 300
}

output "hub_next_ipv4" {
  description = "The new box's Primary IPv4"
  value       = hcloud_primary_ip.hub_v4.ip_address
}

output "hub_next_ipv6" {
  description = "The new box's Primary IPv6 /64; it uses ::1"
  value       = hcloud_primary_ip.hub_v6.ip_network
}
