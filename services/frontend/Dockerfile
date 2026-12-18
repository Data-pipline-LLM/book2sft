FROM nginx:1.27-alpine AS base

FROM base
COPY services/frontend/src/ /usr/share/nginx/html/
COPY services/frontend/nginx.conf /etc/nginx/conf.d/default.conf
EXPOSE 8080
