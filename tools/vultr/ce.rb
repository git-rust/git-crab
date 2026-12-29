# Omnibus on the disposable E8 bridge. Only the HTTP listener is published.
external_url 'http://127.0.0.1:3457'
nginx['listen_port'] = 8080
nginx['listen_https'] = false
letsencrypt['enable'] = false
puma['listen'] = '127.0.0.1'
puma['port'] = 8188
puma['worker_processes'] = 0
sidekiq['concurrency'] = 4
gitlab_kas['enable'] = true
logrotate['enable'] = true
prometheus_monitoring['enable'] = false
gitlab_rails['gitlab_email_enabled'] = false
gitlab_rails['smtp_enable'] = false
gitlab_rails['usage_ping_enabled'] = false
gitlab_rails['gitlab_shell_ssh_port'] = 18448
registry_external_url 'http://127.0.0.1:5050'
registry['database'] = { 'enabled' => true }
