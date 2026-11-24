/**
 * 中文是源语言：界面文案本身就是中文，不需要一份 7,700+ 项的恒等映射。
 *
 * 以前这里从 en-US 目录复制全部键生成 identity catalog，导致中文默认模式也要
 * 同步加载 588 KB 的 en-US.ts 并在运行时复制 7,738 项。现在 `t()` 对找不到的
 * 中文键直接回退到源字符串，en-US 只在切换到英文时动态 import。
 */
export const messages: Record<string, string> = {};