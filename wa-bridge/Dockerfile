FROM node:22-alpine

WORKDIR /app

COPY package.json ./
RUN npm install --omit=dev --no-audit --no-fund

COPY index.mjs ./

RUN mkdir -p /app/auth

ENV NODE_OPTIONS="--max-old-space-size=160"

CMD ["node", "index.mjs"]
