# Keep this version equal to @playwright/test in package.json: the image ships the matching browsers
FROM mcr.microsoft.com/playwright:v1.66.1-noble
WORKDIR /e2e
COPY package.json package-lock.json ./
RUN npm ci
COPY . .
CMD ["sh", "run.sh"]
