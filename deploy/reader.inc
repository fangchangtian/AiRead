root /usr/share/nginx/html;
server_tokens off;
client_max_body_size 1m;
client_body_timeout 20s;
client_header_timeout 15s;
limit_conn clients 24;
limit_conn_status 429;
add_header Content-Security-Policy "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; font-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'" always;
add_header Permissions-Policy "camera=(), microphone=(), geolocation=()" always;
add_header Cache-Control "no-store" always;
limit_req_status 429;
add_header X-Content-Type-Options nosniff always;
add_header X-Frame-Options DENY always;
add_header Referrer-Policy no-referrer always;
access_log off;
location / { try_files $uri /index.html; }
location /api/v1/ {
    proxy_hide_header Cache-Control;
    proxy_set_header X-Forwarded-For $remote_addr;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_set_header Forwarded "";
    limit_req zone=api burst=40 nodelay;
    proxy_set_header X-User-Id "";
    proxy_set_header Host $host;
    proxy_http_version 1.1;
    proxy_buffering off;
    proxy_read_timeout 300s;
    proxy_pass http://api:8000/;
    location = /api/v1/books/workspace/identity {
        limit_req zone=bootstrap burst=10 nodelay;
        proxy_pass http://api:8000/books/workspace/identity;
    }
    location = /api/v1/books {
        client_max_body_size 31m;
        limit_req zone=api burst=40 nodelay;
        limit_req zone=imports burst=5 nodelay;
        proxy_pass http://api:8000/books;
    }
}
