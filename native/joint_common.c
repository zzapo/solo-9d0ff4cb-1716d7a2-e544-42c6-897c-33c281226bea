/* 联调样例公共组件实现（Build ID 实测 / 插件装入 / 行读取）。 */
#define _GNU_SOURCE
#include "joint_common.h"

#include <dlfcn.h>
#include <elf.h>
#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

int jc_read_build_id(const char *path, char *out, size_t outsz) {
    int fd = open(path, O_RDONLY);
    if (fd < 0) return -1;

    unsigned char ident[EI_NIDENT];
    ssize_t n = read(fd, ident, EI_NIDENT);
    if (n != EI_NIDENT || memcmp(ident, ELFMAG, SELFMAG) != 0) {
        close(fd);
        return -1;
    }

    int rc = -1;
    if (ident[EI_CLASS] == ELFCLASS64) {
        Elf64_Ehdr eh;
        if (lseek(fd, 0, SEEK_SET) < 0 || read(fd, &eh, sizeof(eh)) != (ssize_t)sizeof(eh))
            goto out;
        size_t phsz = (size_t)eh.e_phentsize * eh.e_phnum;
        Elf64_Phdr *ph = malloc(phsz);
        if (!ph) goto out;
        if (pread(fd, ph, phsz, eh.e_phoff) != (ssize_t)phsz) goto free_out;

        for (int i = 0; i < eh.e_phnum; i++) {
            if (ph[i].p_type != PT_NOTE) continue;
            size_t sz = ph[i].p_filesz;
            unsigned char *buf = malloc(sz);
            if (!buf) continue;
            if (pread(fd, buf, sz, ph[i].p_offset) != (ssize_t)sz) { free(buf); continue; }
            size_t off = 0;
            while (off + sizeof(Elf64_Nhdr) <= sz) {
                Elf64_Nhdr nh;
                memcpy(&nh, buf + off, sizeof(nh));
                size_t name_end = off + sizeof(Elf64_Nhdr);
                size_t desc_off = name_end + ((nh.n_namesz + 3) & ~(size_t)3);
                size_t desc_end = desc_off + ((nh.n_descsz + 3) & ~(size_t)3);
                if (desc_end > sz) break;
                if (nh.n_type == NT_GNU_BUILD_ID && nh.n_namesz == 4 &&
                    name_end + 4 <= sz && memcmp(buf + name_end, "GNU", 4) == 0) {
                    size_t pos = 0;
                    for (size_t k = 0; k < nh.n_descsz && pos + 2 < outsz; k++)
                        pos += (size_t)snprintf(out + pos, outsz - pos, "%02x", buf[desc_off + k]);
                    if (pos < outsz) out[pos] = '\0';
                    rc = 0;
                    free(buf);
                    goto free_out;
                }
                off = desc_end;
            }
            free(buf);
        }
free_out:
        free(ph);
    }
out:
    close(fd);
    return rc;
}

int jc_build_id_of_addr(void *fn_addr, char *out, size_t outsz) {
    Dl_info info;
    if (dladdr(fn_addr, &info) == 0 || !info.dli_fname) return -1;
    return jc_read_build_id(info.dli_fname, out, outsz);
}

void jc_json_escape(const char *s, char *out, size_t outsz) {
    size_t pos = 0;
    for (size_t i = 0; s[i] && pos + 2 < outsz; i++) {
        unsigned char c = (unsigned char)s[i];
        if (c == '"' || c == '\\') { if (pos + 2 >= outsz) break; out[pos++] = '\\'; out[pos++] = (char)c; }
        else if (c < 0x20) pos += (size_t)snprintf(out + pos, outsz - pos, "\\u%04x", c);
        else out[pos++] = (char)c;
    }
    out[pos] = '\0';
}

int jc_plugin_load(const char *path,
                   jc_tare_fn *tare, jc_convert_fn *convert,
                   char *build_id, size_t bid_sz,
                   char *errbuf, size_t err_sz) {
    void *handle = dlopen(path, RTLD_NOW | RTLD_LOCAL);
    if (!handle) {
        snprintf(errbuf, err_sz, "dlopen 失败: %s", dlerror());
        return -1;
    }
    dlerror();
    jc_tare_fn t = (jc_tare_fn)dlsym(handle, "probe_tare");
    char *err = dlerror();
    if (err || !t) {
        snprintf(errbuf, err_sz, "dlsym 失败: %s", err ? err : "probe_tare 未找到");
        return -1;
    }
    jc_convert_fn c = (jc_convert_fn)dlsym(handle, "probe_convert");
    err = dlerror();
    if (err || !c) {
        snprintf(errbuf, err_sz, "dlsym 失败: %s", err ? err : "probe_convert 未找到");
        return -1;
    }
    if (jc_build_id_of_addr((void *)c, build_id, bid_sz) != 0) {
        snprintf(errbuf, err_sz, "无法从函数地址确定 Build ID");
        return -1;
    }
    *tare = t;
    *convert = c;
    return 0;
}

int jc_read_line_fd(int fd, char *buf, size_t cap) {
    size_t n = 0;
    for (;;) {
        char ch;
        ssize_t r = read(fd, &ch, 1);
        if (r == 0) {                      /* EOF */
            if (n == 0) return -1;
            break;
        }
        if (r < 0) {
            if (errno == EINTR) continue;
            return -2;
        }
        if (ch == '\n') break;
        if (n + 1 < cap) buf[n++] = ch;    /* 超长部分丢弃，仍消费到行尾 */
    }
    buf[n] = '\0';
    return (int)n;
}
