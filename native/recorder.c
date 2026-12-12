/*
 * recorder —— 记录机样例（Linux ELF，随联调服务交付）
 *
 * 职责：逐点读取 "点号<TAB>原码"，调用本进程内 dlopen 的探头插件
 *       probe_convert 换算力值并记录，逐点向联调服务回报（含从实际
 *       函数地址实测的 Build ID）。分送模式下校验点号严格连续，
 *       漏点/重点立即报错（不漏不重由本机自证）。
 *
 * 用法：
 *   recorder --lib 插件路径 --tare 去皮原码              分送：数据走 stdin
 *   recorder --lib 插件路径 --tare 去皮原码 --data-fd N  共读：数据走共享管道
 *
 * stdin 命令（行）：
 *   分送  POINT<TAB>点号<TAB>原码
 *   共读  READ                          （从 --data-fd 读一行 "点号<TAB>原码"）
 *   通用  QUIT
 *
 * stdout 事件：READY / READ / ERROR，后随 TAB + JSON。
 */
#define _GNU_SOURCE
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

#include "joint_common.h"

static jc_tare_fn g_tare;
static jc_convert_fn g_convert;
static char g_bid[128];          /* 插件库 Build ID（启动时实测） */
static long g_expect = 1;        /* 分送模式：下一个应到的点号 */
static long g_read_count = 0;
static long g_peak_point = -1;   /* 本机实测峰值所在点号 */
static int32_t g_peak_force = 0; /* 本机实测峰值 */

static void emit_error(const char *stage, const char *detail) {
    char esc[1024];
    jc_json_escape(detail ? detail : "", esc, sizeof(esc));
    printf("ERROR\t{\"stage\":\"%s\",\"message\":\"%s\"}\n", stage, esc);
    fflush(stdout);
}

/* 换算并回报一点；点号不连续（仅分送校验）返回 -1 */
static int record_point(long point, long raw) {
    int32_t force = g_convert((int32_t)raw);
    char bid[128];
    if (jc_build_id_of_addr((void *)g_convert, bid, sizeof(bid)) != 0) {
        emit_error("build_id", "dladdr 反查失败");
        return -1;
    }
    g_read_count++;
    if (g_peak_point < 0 || force > g_peak_force) {
        g_peak_force = force;
        g_peak_point = point;
    }
    printf("READ\t{\"pid\":%ld,\"role\":\"recorder\",\"point\":%ld,\"raw\":%ld,"
           "\"force\":%d,\"function_build_id\":\"%s\","
           "\"peak\":{\"point\":%ld,\"force\":%d}}\n",
           (long)getpid(), point, raw, (int)force, bid,
           g_peak_point, (int)g_peak_force);
    fflush(stdout);
    return 0;
}

static void usage(const char *argv0) {
    fprintf(stderr,
        "用法:\n"
        "  分送: %s --lib 插件路径 --tare 去皮原码\n"
        "  共读: %s --lib 插件路径 --tare 去皮原码 --data-fd N\n",
        argv0, argv0);
}

int main(int argc, char **argv) {
    char lib_path[1024] = {0};
    long tare = 0;
    int have_tare = 0;
    int data_fd = -1;              /* <0: 分送（数据走 stdin）；>=0: 共读共享管道 */

    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--lib") == 0 && i + 1 < argc) {
            snprintf(lib_path, sizeof(lib_path), "%s", argv[++i]);
        } else if (strcmp(argv[i], "--tare") == 0 && i + 1 < argc) {
            tare = strtol(argv[++i], NULL, 10);
            have_tare = 1;
        } else if (strcmp(argv[i], "--data-fd") == 0 && i + 1 < argc) {
            data_fd = atoi(argv[++i]);
        } else {
            usage(argv[0]);
            return 2;
        }
    }
    if (!lib_path[0] || !have_tare) { usage(argv[0]); return 2; }

    char err[256];
    if (jc_plugin_load(lib_path, &g_tare, &g_convert, g_bid, sizeof(g_bid),
                       err, sizeof(err)) != 0) {
        emit_error("plugin", err);
        return 1;
    }
    g_tare((int32_t)tare);         /* 本机零点：去皮原码 */

    /* 实测数据通道 inode：共读为共享管道，分送为自己的 stdin 管道 */
    struct stat st;
    long data_inode = -1;
    if (fstat(data_fd >= 0 ? data_fd : STDIN_FILENO, &st) == 0)
        data_inode = (long)st.st_ino;

    char esc[1100];
    jc_json_escape(lib_path, esc, sizeof(esc));
    printf("READY\t{\"pid\":%ld,\"role\":\"recorder\",\"mode\":\"%s\","
           "\"lib\":\"%s\",\"tare\":%ld,\"function_build_id\":\"%s\","
           "\"pipe_inode\":%ld}\n",
           (long)getpid(), data_fd >= 0 ? "shared" : "split",
           esc, tare, g_bid, data_inode);
    fflush(stdout);

    char line[256];
    while (fgets(line, sizeof(line), stdin)) {
        char *cmd = strtok(line, "\t\n");
        if (!cmd) continue;

        if (strcmp(cmd, "QUIT") == 0) {
            break;
        } else if (strcmp(cmd, "READ") == 0 && data_fd >= 0) {
            /* 共读：从共享管道取一点（同一时刻只有被指定的读者在读） */
            char rec[128];
            if (jc_read_line_fd(data_fd, rec, sizeof(rec)) <= 0) {
                emit_error("pipe", "共享管道读取失败或对端已关闭");
                continue;
            }
            char *p_s = strtok(rec, "\t");
            char *r_s = strtok(NULL, "\t");
            if (!p_s || !r_s) { emit_error("protocol", "管道记录格式: 点号<TAB>原码"); continue; }
            record_point(strtol(p_s, NULL, 10), strtol(r_s, NULL, 10));
        } else if (strcmp(cmd, "POINT") == 0 && data_fd < 0) {
            /* 分送：服务逐点直送，本机校验点号连续（不漏不重） */
            char *p_s = strtok(NULL, "\t");
            char *r_s = strtok(NULL, "\t");
            if (!p_s || !r_s) { emit_error("protocol", "POINT 格式: POINT<TAB>点号<TAB>原码"); continue; }
            long point = strtol(p_s, NULL, 10);
            if (point != g_expect) {
                char msg[160];
                snprintf(msg, sizeof(msg),
                         "点号不连续：期望 %ld，实到 %ld（漏点或重点）", g_expect, point);
                emit_error("sequence", msg);
                continue;
            }
            g_expect++;
            record_point(point, strtol(r_s, NULL, 10));
        } else {
            emit_error("protocol", data_fd >= 0
                       ? "共读模式命令: READ | QUIT"
                       : "分送模式命令: POINT<TAB>点号<TAB>原码 | QUIT");
        }
    }
    return 0;
}
