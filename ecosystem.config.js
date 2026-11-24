module.exports = {
  apps: [
    {
      name: 'atlas-backend',
      cwd: './core',
      script: 'python',
      args: '-m uvicorn atlas.server:app --host 127.0.0.1 --port 8765',
      interpreter: 'none',
      autorestart: true,
      watch: false,
      max_memory_restart: '500M',
      env: {
        // 不在这里硬编码任何网关地址或密钥：ATLAS_API_BASE / ATLAS_API_KEY
        // 会覆盖 config/atlas.toml 和 data/user-settings.json。仅当调用者
        // 显式导出了环境变量时才透传，否则让 Atlas 读取自己的配置。
        ...(process.env.ATLAS_API_BASE
          ? { ATLAS_API_BASE: process.env.ATLAS_API_BASE }
          : {}),
        ...(process.env.ATLAS_API_KEY
          ? { ATLAS_API_KEY: process.env.ATLAS_API_KEY }
          : {}),
      },
    },
  ],
};
