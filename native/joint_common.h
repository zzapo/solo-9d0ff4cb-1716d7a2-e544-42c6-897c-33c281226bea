#ifndef JOINT_COMMON_H
#define JOINT_COMMON_H

/*
 * 联调样例（记录机 recorder / 副屏 display）公共组件。
 *
 * 与试跑执行器 worker.c 同源的两项能力：
 *   - 纯读 ELF 的 GNU Build ID 解析（不依赖 binutils）；
 *   - 由实际函数地址经 dladdr 反查所属库的 Build ID。
 * 另加联调所需的插件装入与行读取小工具。
 */
#include <stddef.h>
#include <stdint.h>

typedef void (*jc_tare_fn)(int32_t);
typedef int32_t (*jc_convert_fn)(int32_t);

/* 解析 ELF 文件的 GNU Build ID，成功返回 0，hex 写入 out（不含 0x 前缀） */
int jc_read_build_id(const char *path, char *out, size_t outsz);

/* 由实际函数地址反查其所属 ELF 的 Build ID */
int jc_build_id_of_addr(void *fn_addr, char *out, size_t outsz);

/* JSON 字符串基本转义 */
void jc_json_escape(const char *s, char *out, size_t outsz);

/*
 * 以 RTLD_NOW|RTLD_LOCAL 装入探头插件，解析 probe_tare/probe_convert，
 * 并从实际函数地址实测所属库 Build ID。成功返回 0，失败返回 -1 且
 * errbuf 内含原因。
 */
int jc_plugin_load(const char *path,
                   jc_tare_fn *tare, jc_convert_fn *convert,
                   char *build_id, size_t bid_sz,
                   char *errbuf, size_t err_sz);

/*
 * 从 fd 读入一行（不含 \n）。返回读到的字节数；
 * 对端已关闭且无数据可读时返回 -1；读错误返回 -2。
 */
int jc_read_line_fd(int fd, char *buf, size_t cap);

#endif /* JOINT_COMMON_H */
