FROM node:20-alpine
WORKDIR /app
# 用 lock 文件安装，保证镜像依赖与本地/CI 完全一致
COPY package.json package-lock.json ./
RUN npm ci
COPY . .
EXPOSE 5173
CMD ["npm", "run", "dev"]
