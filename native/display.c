/*
 * display —— 副屏样例（Linux ELF，随联调服务交付）
 *
 * 职责：逐点读取 "点号<TAB>原码"，调用本进程内 dlopen 的探头插件
 *       probe_convert 换算力值，先回报 READ（已读），再“显示”并回报
 *       SHOWN（已显示）。显示点号严格递增由联调服务的投递顺序保证。
 *
 * 调试钩子（复现“已读未显示”窗口）：
 *   ARM<TAB>点号  —— 布防后，读到该点号即回报 READ，随后在显示前
 *                    raise(SIGSTOP) 自我暂停，由联调服务在此窗口内
 *                    SIGKILL 强停本进程。
 *
 * 用法：
 *   display --lib 插件路径 --tare 去皮原码              分送：数据走 stdin
 *   display --lib 插件路径 --tare 去皮原码 --data-fd N  共读：数据走共享管道
 *
 * stdin 命令（行）：
 *   分送  POINT<TAB>点号<TAB>原码
 *   共读  READ                          （从 --data-fd 读一行 "点号<TAB>原码"）
 *   通用  ARM<TAB>点号 / QUIT
 *
 * stdout 事件：READY / READ / SHOWN / ARMED / ERROR，后随 TAB + JSON。
 */
#define _GNU_SOURCE
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

#include "joint_common.h"

static jc_tare_fn g_tare;
static jc_convert_fn g_convert;
static char g_bid[128];
static long g_armed = -1;        /* 布防点号：读到即停在显示前 */
static long g_read_count = 0;
static long g_shown_count = 0;
static long g_last_shown = 0;    /* 已显示的最大点号（严格递增自证） */

static void emit_error(const char *stage, const char *detail) {
    char esc[1024];
    jc_json_escape(detail ? detail : "", esc, sizeof(esc));
    printf("ERROR\t{\"stage\":\"%s\",\"message\":\"%s\"}\n", stage, esc);
    fflush(stdout);
}

/* 读到一点：换算并回报 READ；若该点被布防，则停在显示前（返回 1 表示未显示） */
static int on_point(long point, long raw) {
    int32_t force = g_convert((int32_t)raw);
    char bid[128];
    if (jc_build_id_of_addr((void *)g_convert, bid, sizeof(bid)) != 0) {
        emit_error("build_id", "dladdr 反查失败");
        return 1;
    }
    g_read_count++;
    printf("READ\t{\"pid\":%ld,\"role\":\"display\",\"point\":%ld,\"raw\":%ld,"
           "\"force\":%d,\"function_build_id\":\"%s\"}\n",
           (long)getpid(), point, raw, (int)force, bid);
    fflush(stdout);

    if (point == g_armed) {
        g_armed = -1;
        /* 已读未显示：停在这里，等待联调服务强停（SIGKILL）。
         * 若被继续而非强停（非预期路径），本点保持未显示并继续循环。 */
        raise(SIGSTOP);
        return 1;
    }

    /* 显示：点号必须严格递增，否则属于联调服务投递错误 */
    if (point <= g_last_shown) {
        char msg[160];
        snprintf(msg, sizeof(msg),
                 "显示点号未严格递增：已显示到 %ld，又到 %ld", g_last_shown, point);
        emit_error("sequence", msg);
        return 1;
    }
    g_last_shown = point;
    g_shown_count++;
    printf("SHOWN\t{\"pid\":%ld,\"role\":\"display\",\"point\":%ld,\"force\":%d}\n",
           (long)getpid(), point, (int)force);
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
    int data_fd = -1;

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
    g_tare((int32_t)tare);

    struct stat st;
    long data_inode = -1;
    if (fstat(data_fd >= 0 ? data_fd : STDIN_FILENO, &st) == 0)
        data_inode = (long)st.st_ino;

    char esc[1100];
    jc_json_escape(lib_path, esc, sizeof(esc));
    printf("READY\t{\"pid\":%ld,\"role\":\"display\",\"mode\":\"%s\","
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
        } else if (strcmp(cmd, "ARM") == 0) {
            char *p_s = strtok(NULL, "\t");
            if (!p_s) { emit_error("protocol", "ARM 格式: ARM<TAB>点号"); continue; }
            g_armed = strtol(p_s, NULL, 10);
            printf("ARMED\t{\"pid\":%ld,\"point\":%ld}\n", (long)getpid(), g_armed);
            fflush(stdout);
        } else if (strcmp(cmd, "READ") == 0 && data_fd >= 0) {
            char rec[128];
            if (jc_read_line_fd(data_fd, rec, sizeof(rec)) <= 0) {
                emit_error("pipe", "共享管道读取失败或对端已关闭");
                continue;
            }
            char *p_s = strtok(rec, "\t");
            char *r_s = strtok(NULL, "\t");
            if (!p_s || !r_s) { emit_error("protocol", "管道记录格式: 点号<TAB>原码"); continue; }
            on_point(strtol(p_s, NULL, 10), strtol(r_s, NULL, 10));
        } else if (strcmp(cmd, "POINT") == 0 && data_fd < 0) {
            char *p_s = strtok(NULL, "\t");
            char *r_s = strtok(NULL, "\t");
            if (!p_s || !r_s) { emit_error("protocol", "POINT 格式: POINT<TAB>点号<TAB>原码"); continue; }
            on_point(strtol(p_s, NULL, 10), strtol(r_s, NULL, 10));
        } else {
            emit_error("protocol", data_fd >= 0
                       ? "共读模式命令: READ | ARM | QUIT"
                       : "分送模式命令: POINT | ARM | QUIT");
        }
    }
    return 0;
}
