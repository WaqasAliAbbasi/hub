output "server_ipv4" {
  description = "The hub box's IPv4 (Primary IP hub-v4)"
  value       = local.hub_ipv4
}

output "server_ipv6" {
  description = "The hub box's IPv6 (::1 of Primary IP hub-v6)"
  value       = local.hub_ipv6
}

output "ssh" {
  value = "ssh root@ssh.waqasali.dev"
}
