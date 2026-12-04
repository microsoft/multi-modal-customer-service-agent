# Stage 1: Build the React app
FROM node:22-alpine AS build
WORKDIR /app

COPY package*.json ./
RUN npm ci

COPY . .
RUN npm run build

# Stage 2: Production BFF & static asset server
FROM node:22-alpine
WORKDIR /app
ENV NODE_ENV=production

COPY --from=build /app/dist ./dist
COPY server.cjs ./
COPY package*.json ./

RUN npm ci --omit=dev && chown -R node:node /app
USER node

EXPOSE 3000

CMD ["node", "server.cjs"]