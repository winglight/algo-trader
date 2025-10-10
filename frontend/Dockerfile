# syntax=docker/dockerfile:1

# --- Build stage -----------------------------------------------------------
FROM node:20-alpine AS build
WORKDIR /app

ENV NODE_ENV=production

ARG VITE_API_BASE_URL="http://localhost:8000"
ARG VITE_WS_URL="ws://localhost:8000/ws"
ENV VITE_API_BASE_URL=${VITE_API_BASE_URL}
ENV VITE_WS_URL=${VITE_WS_URL}

COPY package.json package-lock.json* ./
RUN npm install

COPY . .
RUN npm run build

# --- Runtime stage ---------------------------------------------------------
FROM nginx:1.25-alpine AS runtime

# Provide a basic health check endpoint and SPA fallback configuration
COPY docker/nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=build /app/dist /usr/share/nginx/html

EXPOSE 80
CMD ["nginx", "-g", "daemon off;"]
