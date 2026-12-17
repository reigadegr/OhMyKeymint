// App-local Java hook glue. Selection remains in OMK's Rust configuration path.
#include <android/log.h>
#include <dlfcn.h>
#include <elf.h>
#include <fcntl.h>
#include <jni.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>
#include <cstring>
#include <string_view>
#include <vector>
#include "dobby.h"
#include "lsplant.hpp"
#include "xz.h"
#include "engineer_dex.h"

namespace {
constexpr size_t kMaxElfSize = 128 * 1024 * 1024;
constexpr size_t kMaxDebugDataSize = 32 * 1024 * 1024;
constexpr uint32_t kMaxXzDictSize = 1u << 26;

bool decompress_xz(const unsigned char* src, size_t src_size,
        std::vector<unsigned char>& out) {
    out.clear();
    if (!src || src_size == 0) return false;

    static bool crc_initialized = false;
    if (!crc_initialized) {
        xz_crc32_init();
        xz_crc64_init();
        crc_initialized = true;
    }

    xz_dec* decoder = xz_dec_init(XZ_DYNALLOC, kMaxXzDictSize);
    if (!decoder) return false;

    xz_buf buf {};
    buf.in = src;
    buf.in_pos = 0;
    buf.in_size = src_size;

    constexpr size_t kChunkSize = 64 * 1024;
    out.resize(kChunkSize);
    buf.out = out.data();
    buf.out_pos = 0;
    buf.out_size = out.size();

    bool ok = false;
    while (true) {
        const xz_ret ret = xz_dec_run(decoder, &buf);
        if (ret == XZ_STREAM_END) {
            out.resize(buf.out_pos);
            ok = true;
            break;
        }
        if (ret == XZ_UNSUPPORTED_CHECK) {
            continue;
        }
        if (ret != XZ_OK) {
            break;
        }
        if (buf.out_pos == buf.out_size) {
            if (out.size() >= kMaxDebugDataSize) break;
            const size_t remaining = kMaxDebugDataSize - out.size();
            const size_t grow = out.size() < remaining ? out.size() : remaining;
            out.resize(out.size() + grow);
            buf.out = out.data();
            buf.out_size = out.size();
        } else if (buf.in_pos == buf.in_size) {
            break;
        }
    }

    xz_dec_end(decoder);
    if (!ok) out.clear();
    return ok;
}

struct ArtSymbols {
    std::vector<unsigned char> image;
    std::vector<unsigned char> debugdata;
    uintptr_t base = 0;
    uintptr_t load_bias = 0;

    static uintptr_t compute_load_bias(const std::vector<unsigned char>& elf, uintptr_t map_base) {
        if (elf.size() < sizeof(Elf64_Ehdr)) return map_base;
        const auto* header = reinterpret_cast<const Elf64_Ehdr*>(elf.data());
        if (memcmp(header->e_ident, ELFMAG, SELFMAG) || header->e_ident[EI_CLASS] != ELFCLASS64
                || header->e_phentsize != sizeof(Elf64_Phdr)
                || header->e_phoff > elf.size()
                || header->e_phnum > (elf.size() - header->e_phoff) / sizeof(Elf64_Phdr)) {
            return map_base;
        }
        const auto* phdrs = reinterpret_cast<const Elf64_Phdr*>(elf.data() + header->e_phoff);
        for (size_t i = 0; i < header->e_phnum; ++i) {
            if (phdrs[i].p_type == PT_LOAD) {
                return map_base >= phdrs[i].p_vaddr ? map_base - phdrs[i].p_vaddr : map_base;
            }
        }
        return map_base;
    }

    void load_debugdata() {
        debugdata.clear();
        if (image.size() < sizeof(Elf64_Ehdr)) return;
        const auto* header = reinterpret_cast<const Elf64_Ehdr*>(image.data());
        if (memcmp(header->e_ident, ELFMAG, SELFMAG) || header->e_ident[EI_CLASS] != ELFCLASS64
                || header->e_shentsize != sizeof(Elf64_Shdr)
                || header->e_shoff > image.size()
                || header->e_shnum > (image.size() - header->e_shoff) / sizeof(Elf64_Shdr)
                || header->e_shstrndx >= header->e_shnum) {
            return;
        }
        const auto* sections = reinterpret_cast<const Elf64_Shdr*>(image.data() + header->e_shoff);
        const auto& shstr = sections[header->e_shstrndx];
        if (shstr.sh_offset > image.size() || shstr.sh_size > image.size() - shstr.sh_offset) {
            return;
        }
        for (size_t i = 0; i < header->e_shnum; ++i) {
            const auto& section = sections[i];
            if (section.sh_name >= shstr.sh_size
                    || section.sh_offset > image.size()
                    || section.sh_size > image.size() - section.sh_offset
                    || section.sh_size == 0) {
                continue;
            }
            const char* name = reinterpret_cast<const char*>(
                    image.data() + shstr.sh_offset + section.sh_name);
            const void* nul = memchr(name, 0, shstr.sh_size - section.sh_name);
            if (!nul) continue;
            std::string_view section_name(name, static_cast<const char*>(nul) - name);
            if (section_name == ".gnu_debugdata") {
                decompress_xz(image.data() + section.sh_offset, section.sh_size, debugdata);
                return;
            }
        }
    }

    bool load() {
        FILE* maps = fopen("/proc/self/maps", "re");
        if (!maps) return false;
        char line[4096], path[2048] = {};
        unsigned long start, end, offset;
        uintptr_t found_base = 0;
        while (fgets(line, sizeof(line), maps)) {
            char candidate[2048] = {};
            if (sscanf(line, "%lx-%lx %*4s %lx %*s %*s %2047s", &start, &end, &offset, candidate) == 4
                    && std::string_view(candidate).ends_with("/libart.so") && offset == 0) {
                found_base = start;
                std::strcpy(path, candidate);
                break;
            }
        }
        fclose(maps);
        if (!found_base) return false;
        int fd = open(path, O_RDONLY | O_CLOEXEC);
        if (fd < 0) return false;
        struct stat st {};
        if (fstat(fd, &st) || st.st_size <= 0 || static_cast<size_t>(st.st_size) > kMaxElfSize) {
            close(fd); return false;
        }
        image.resize(st.st_size);
        size_t done = 0;
        while (done < image.size()) {
            ssize_t count = read(fd, image.data() + done, image.size() - done);
            if (count <= 0) break;
            done += count;
        }
        close(fd);
        if (done != image.size()) {
            image.clear();
            return false;
        }
        base = found_base;
        load_bias = compute_load_bias(image, found_base);
        load_debugdata();
        return true;
    }

    static void* find_in_elf(const std::vector<unsigned char>& elf, uintptr_t bias,
            std::string_view name, bool prefix) {
        if (elf.size() < sizeof(Elf64_Ehdr)) return nullptr;
        const auto* header = reinterpret_cast<const Elf64_Ehdr*>(elf.data());
        if (memcmp(header->e_ident, ELFMAG, SELFMAG) || header->e_ident[EI_CLASS] != ELFCLASS64
                || header->e_shentsize != sizeof(Elf64_Shdr)
                || header->e_shoff > elf.size()
                || header->e_shnum > (elf.size() - header->e_shoff) / sizeof(Elf64_Shdr)) return nullptr;
        const auto* sections = reinterpret_cast<const Elf64_Shdr*>(elf.data() + header->e_shoff);
        for (size_t i = 0; i < header->e_shnum; ++i) {
            const auto& section = sections[i];
            if ((section.sh_type != SHT_SYMTAB && section.sh_type != SHT_DYNSYM)
                    || section.sh_entsize != sizeof(Elf64_Sym) || section.sh_link >= header->e_shnum
                    || section.sh_offset > elf.size() || section.sh_size > elf.size() - section.sh_offset) continue;
            const auto& strings = sections[section.sh_link];
            if (strings.sh_offset > elf.size() || strings.sh_size > elf.size() - strings.sh_offset) continue;
            const auto* symbols = reinterpret_cast<const Elf64_Sym*>(elf.data() + section.sh_offset);
            for (size_t j = 0; j < section.sh_size / sizeof(Elf64_Sym); ++j) {
                const auto& symbol = symbols[j];
                if (!symbol.st_value || symbol.st_shndx == SHN_UNDEF || symbol.st_name >= strings.sh_size) continue;
                const char* text = reinterpret_cast<const char*>(elf.data() + strings.sh_offset + symbol.st_name);
                const void* nul = memchr(text, 0, strings.sh_size - symbol.st_name);
                if (!nul) continue;
                std::string_view candidate(text, static_cast<const char*>(nul) - text);
                if (prefix ? candidate.starts_with(name) : candidate == name)
                    return reinterpret_cast<void*>(bias + symbol.st_value);
            }
        }
        return nullptr;
    }

    void* find(std::string_view name, bool prefix) const {
        if (void* sym = find_in_elf(image, load_bias, name, prefix)) return sym;
        if (!debugdata.empty()) return find_in_elf(debugdata, load_bias, name, prefix);
        return nullptr;
    }
};

jobject hook(JNIEnv* env, jclass, jobject target, jobject owner, jobject callback) {
    return lsplant::Hook(env, target, owner, callback);
}
jboolean deoptimize(JNIEnv* env, jclass, jobject method) {
    return lsplant::Deoptimize(env, method);
}

ArtSymbols art_symbols;

bool init_lsplant(JNIEnv* env, std::string_view generated_class_name,
        std::string_view generated_source_name) {
    if (!art_symbols.base && !art_symbols.load()) return false;
    const lsplant::InitInfo info {
        .inline_hooker = [](void* target, void* replacement) -> void* {
            void* original = nullptr;
            return DobbyHook(target, replacement, &original) == 0 ? original : nullptr;
        },
        .inline_unhooker = [](void* target) { return DobbyDestroy(target) == 0; },
        .art_symbol_resolver = [](std::string_view name) { return art_symbols.find(name, false); },
        .art_symbol_prefix_resolver = [](std::string_view name) {
            return art_symbols.find(name, true);
        },
        .generated_class_name = generated_class_name,
        .generated_source_name = generated_source_name,
        .generated_field_name = "hooker",
        .generated_method_name = "{target}",
        .executable_memory_allocator = {},
        .executable_memory_recycler = {}
    };
    return lsplant::Init(env, info);
}

jclass load_bridge_class(JNIEnv* env, const char* class_name) {
    jobject buffer = env->NewDirectByteBuffer(
            const_cast<uint8_t*>(omk_engineer_dex), sizeof(omk_engineer_dex));
    if (env->ExceptionCheck() || !buffer) return nullptr;
    jclass loader_class = env->FindClass("java/lang/ClassLoader");
    if (env->ExceptionCheck() || !loader_class) return nullptr;
    jmethodID system_loader = env->GetStaticMethodID(
            loader_class, "getSystemClassLoader", "()Ljava/lang/ClassLoader;");
    if (env->ExceptionCheck() || !system_loader) return nullptr;
    jobject parent = env->CallStaticObjectMethod(loader_class, system_loader);
    if (env->ExceptionCheck() || !parent) return nullptr;
    jclass memory_loader = env->FindClass("dalvik/system/InMemoryDexClassLoader");
    if (env->ExceptionCheck() || !memory_loader) return nullptr;
    jmethodID constructor = env->GetMethodID(
            memory_loader, "<init>", "(Ljava/nio/ByteBuffer;Ljava/lang/ClassLoader;)V");
    if (env->ExceptionCheck() || !constructor) return nullptr;
    jobject loader = env->NewObject(memory_loader, constructor, buffer, parent);
    if (env->ExceptionCheck() || !loader) return nullptr;
    jmethodID load_class = env->GetMethodID(
            loader_class, "loadClass", "(Ljava/lang/String;)Ljava/lang/Class;");
    if (env->ExceptionCheck() || !load_class) return nullptr;
    jstring name = env->NewStringUTF(class_name);
    if (env->ExceptionCheck() || !name) return nullptr;
    auto bridge = static_cast<jclass>(env->CallObjectMethod(loader, load_class, name));
    return env->ExceptionCheck() ? nullptr : bridge;
}
} // namespace

extern "C" __attribute__((visibility("default"))) bool omk_engineer_install(
        JNIEnv* env, const uint8_t* dex, size_t length, void* selected) {
    static_cast<void>(dex);
    static_cast<void>(length);
    if (!init_lsplant(env, "OmkEngineerDisplay_", "OMK EngineerMode display")) return false;
    jclass bridge = load_bridge_class(env, "omk.engineer.EngineerDisplay");
    if (env->ExceptionCheck() || !bridge) return false;
    JNINativeMethod methods[] = {
        {const_cast<char*>("hook"), const_cast<char*>("(Ljava/lang/reflect/Method;Ljava/lang/Object;Ljava/lang/reflect/Method;)Ljava/lang/reflect/Method;"), reinterpret_cast<void*>(hook)},
        {const_cast<char*>("deoptimize"), const_cast<char*>("(Ljava/lang/reflect/Method;)Z"), reinterpret_cast<void*>(deoptimize)},
        {const_cast<char*>("selected"), const_cast<char*>("()Z"), selected}
    };
    if (env->RegisterNatives(bridge, methods, 3) != 0) return false;
    jmethodID install = env->GetStaticMethodID(bridge, "install", "()V");
    if (!install) return false;
    env->CallStaticVoidMethod(bridge, install);
    return !env->ExceptionCheck();
}

extern "C" __attribute__((visibility("default"))) bool omk_strongbox_mask_install(
        JNIEnv* env) {
    if (!init_lsplant(env, "OmkStrongBoxFeatureMask_", "OMK StrongBox feature mask")) {
        return false;
    }
    jclass bridge = load_bridge_class(env, "omk.strongbox.StrongBoxFeatureMask");
    if (env->ExceptionCheck() || !bridge) return false;
    JNINativeMethod methods[] = {
        {const_cast<char*>("hook"),
         const_cast<char*>("(Ljava/lang/reflect/Method;Ljava/lang/Object;Ljava/lang/reflect/Method;)Ljava/lang/reflect/Method;"),
         reinterpret_cast<void*>(hook)}
    };
    if (env->RegisterNatives(bridge, methods, 1) != 0) return false;
    jmethodID install = env->GetStaticMethodID(bridge, "install", "()V");
    if (!install) return false;
    env->CallStaticVoidMethod(bridge, install);
    return !env->ExceptionCheck();
}
