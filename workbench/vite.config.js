// React 随依赖锁更新。静态分包让页面入口列出运行包需要的全部脚本。
export default {
  build: {
    rollupOptions: {
      output: { manualChunks: { react: ["react", "react-dom/client"] } },
    },
  },
};
