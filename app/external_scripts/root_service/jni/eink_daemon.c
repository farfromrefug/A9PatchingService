#define _GNU_SOURCE
#include <stdio.h>
#include <fcntl.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <sys/stat.h>
#include <errno.h>
#include <android/log.h>
#include <ctype.h>
#include <sys/xattr.h>
#include <sys/wait.h>
#include <signal.h>
#include <dirent.h>
#include <limits.h>
#include <poll.h>
#include <stdint.h>
#include <time.h>
#include <sys/ioctl.h>
#include <linux/input.h>
#include <pthread.h>
#include "network.h"
#include "panel_activity.h"
#include "touch_monitor.h"

static const char* kTAG = "a9EinkService";
#define LOGI(...) ((void)__android_log_print(ANDROID_LOG_INFO, kTAG, __VA_ARGS__))
#define LOGE(...) ((void)__android_log_print(ANDROID_LOG_ERROR, kTAG, __VA_ARGS__))

#define SOCKET_NAME "0a9_eink_socket"
#define BUFFER_SIZE 512
#define SPEED_DISPLAY_MODE "521"
/* Answered to "ver"; daemons without it answer nothing, so A9 Service hides what needs version 1. */
#define DAEMON_VERSION "1"
#define A9_SERVICE_DATA_DIR "/data/data/com.lmqr.ha9_comp_service"
#define NETWORK_TIMEOUT_MS 10000

/*
 * Double tap to wake.
 *
 * The touch controller keeps scanning while the display is off and reports ordinary BTN_TOUCH
 * events, but it never emits KEY_WAKEUP and the device is not marked as waking, so Android
 * discards those events before any of its own code sees them. Detecting the gesture here, from
 * the evdev node directly, sidesteps the input policy entirely. Reading the node does not
 * consume the events, so normal touch handling is unaffected.
 *
 * Armed and disarmed over the socket ("dt1"/"dt0") by the service, which knows the screen state.
 * While disarmed the touch device is closed and the thread blocks on the control pipe alone, so
 * a pocket full of touches costs nothing. The controller itself scans regardless of any of this.
 */
#define TOUCH_DEVICE_NAME "atmel"
#define TAP_MAX_DURATION_MS 250
#define TAP_MAX_MOVEMENT 40
#define DOUBLE_TAP_MAX_GAP_MS 400
#define KEYCODE_WAKEUP "224"
#define EVENT_BATCH 64

static volatile int gDoubleTapEnabled = 0;
/* Lets a socket command interrupt the watcher's poll() straight away. */
static int gDoubleTapPipe[2] = {-1, -1};

static const char* theme_styles[] = {
        "TONAL_SPOT",
        "VIBRANT",
        "RAINBOW",
        "EXPRESSIVE",
        "FRUIT_SALAD",
        "SPRITZ"
};

int valid_number(const char *s) {
    if(strlen(s) > 4 || strlen(s) == 0)
        return 0;

    while (*s)
        if (isdigit(*s++) == 0) return 0;

    return 1;
}

static int valid_display_mode(const char *s) {
    size_t len = strlen(s);
    if (len == 0 || len > 7)
        return 0;
    while (*s)
        if (isdigit(*s++) == 0) return 0;
    return 1;
}

int valid_hex_color(const char *s) {
    if (strlen(s) != 6)
        return 0;

    while (*s)
        if (!isxdigit(*s++)) return 0;

    return 1;
}

void sanitize_input(int theme_style_index, const char* hex_color, char* sanitized_theme_style, char* sanitized_hex_color) {
    if (theme_style_index < 0 || theme_style_index > 5) {
        theme_style_index = 5; // Default to monotone
    }
    strcpy(sanitized_theme_style, theme_styles[theme_style_index]);

    if (!valid_hex_color(hex_color)) {
        strcpy(sanitized_hex_color, "333333");
    } else {
        strcpy(sanitized_hex_color, hex_color);
    }
}

void generate_json_string(char* json_str, const char* theme_style, const char* hex_color) {
    sprintf(json_str, "{\"android.theme.customization.theme_style\":\"%s\",\"android.theme.customization.color_source\":\"preset\",\"android.theme.customization.system_palette\":\"%s\"}", theme_style, hex_color);
}

void execute_settings_command(const char* json_str) {
    pid_t pid = fork();
    if (pid == 0) {
        execl("/system/bin/settings", "settings", "put", "secure", "theme_customization_overlay_packages", json_str, (char *)NULL);
        LOGE("execlp failed: %s", strerror(errno));
        exit(EXIT_FAILURE);
    } else if (pid < 0) {
        LOGE("fork failed: %s", strerror(errno));
    } else {
        wait(NULL);
    }
}

void applyThemeCustomization(int theme_style_index, const char* hex_color) {
    char sanitized_theme_style[20];
    char sanitized_hex_color[7];
    char json_str[BUFFER_SIZE];

    sanitize_input(theme_style_index, hex_color, sanitized_theme_style, sanitized_hex_color);
    generate_json_string(json_str, sanitized_theme_style, sanitized_hex_color);
    execute_settings_command(json_str);
}

void epdForceClear() {
    const char* filePath = "/sys/devices/platform/soc/soc:qcom,dsi-display-primary/epd_force_clear";
    int fd = open(filePath, O_WRONLY);
    if (fd == -1) {
        LOGE("Error writing to %s: %s\n", filePath, strerror(errno));
        return;
    }
    if (write(fd, "1", 1) == -1) {
        LOGE("Error writing to %s: %s\n", filePath, strerror(errno));
    }
    close(fd);
}

void epdCommitBitmap() {
    const char* filePath = "/sys/devices/platform/soc/soc:qcom,dsi-display-primary/epd_commit_bitmap";
    int fd = open(filePath, O_WRONLY);
    if (fd == -1) {
        LOGE("Error writing to %s: %s\n", filePath, strerror(errno));
        return;
    }
    if (write(fd, "1", 1) == -1) {
        LOGE("Error writing to %s: %s\n", filePath, strerror(errno));
    }
    close(fd);
}

void writeToEpdDisplayMode(const char* value) {
    const char* filePath = "/sys/devices/platform/soc/soc:qcom,dsi-display-primary/epd_display_mode";
    if(!valid_display_mode(value)){
        LOGE("Error writing to %s: Invalid Number\n", filePath);
        return;
    }

    int fd = open(filePath, O_WRONLY);
    if (fd == -1) {
        LOGE("Error writing to %s: %s\n", filePath, strerror(errno));
        return;
    }
    if (write(fd, value, strlen(value)) == -1) {
        LOGE("Error writing to %s: %s\n", filePath, strerror(errno));
    }
    close(fd);
}

void setWhiteThreshold(const char* brightness) {
    const char* whiteThresholdPath ="/sys/devices/platform/soc/soc:qcom,dsi-display-primary/epd_white_threshold";
    if(!valid_number(brightness)){
        LOGE("Error writing to %s: Invalid Number\n", whiteThresholdPath);
        return;
    }
    int fd = open(whiteThresholdPath, O_WRONLY);
    if (fd == -1) {
        LOGE("Error writing to %s: %s\n", whiteThresholdPath, strerror(errno));
        return;
    }
    if (write(fd, brightness, strlen(brightness)) == -1) {
        LOGE("Error writing to %s: %s\n", whiteThresholdPath, strerror(errno));
    }
    close(fd);
}

void setBlackThreshold(const char* brightness) {
    const char* blackThresholdPath = "/sys/devices/platform/soc/soc:qcom,dsi-display-primary/epd_black_threshold";
    if(!valid_number(brightness)){
        LOGE("Error writing to %s: Invalid Number\n", blackThresholdPath);
        return;
    }
    int fd = open(blackThresholdPath, O_WRONLY);
    if (fd == -1) {
        LOGE("Error writing to %s: %s\n", blackThresholdPath, strerror(errno));
        return;
    }
    if (write(fd, brightness, strlen(brightness)) == -1) {
        LOGE("Error writing to %s: %s\n", blackThresholdPath, strerror(errno));
    }
    close(fd);
}

void setContrast(const char* brightness) {
    const char* contrastPath = "/sys/devices/platform/soc/soc:qcom,dsi-display-primary/epd_contrast";
    if(!valid_number(brightness)){
        LOGE("Error writing to %s: Invalid Number\n", contrastPath);
        return;
    }
    int fd = open(contrastPath, O_WRONLY);
    if (fd == -1) {
        LOGE("Error writing to %s: %s\n", contrastPath, strerror(errno));
        return;
    }
    if (write(fd, brightness, strlen(brightness)) == -1) {
        LOGE("Error writing to %s: %s\n", contrastPath, strerror(errno));
    }
    close(fd);
}

void writeLockscreenProp(const char* value) {
    if(!valid_number(value)){
        LOGE("Error setting static lockscreen: Invalid Number\n");
        return;
    }
    pid_t pid = fork();
    if (pid == 0) {
        execl("/system/bin/setprop", "setprop", "sys.linevibrator_type", value, (char *)NULL);
        LOGE("execlp failed: %s", strerror(errno));
        exit(EXIT_FAILURE);
    } else if (pid < 0) {
        LOGE("fork failed: %s", strerror(errno));
    } else {
        wait(NULL);
    }
}

void writeMaxBrightnessProp(const char* value) {
    if(!valid_number(value)){
        LOGE("Error setting static lockscreen: Invalid Number\n");
        return;
    }
    pid_t pid = fork();
    if (pid == 0) {
        execl("/system/bin/setprop", "setprop", "sys.linevibrator_touch", value, (char *)NULL);
        LOGE("execlp failed: %s", strerror(errno));
        exit(EXIT_FAILURE);
    } else if (pid < 0) {
        LOGE("fork failed: %s", strerror(errno));
    } else {
        wait(NULL);
    }
}

void writeWakeOnVolumeProp(const char* value) {
    if(!valid_number(value)){
        LOGE("Error setting static lockscreen: Invalid Number\n");
        return;
    }
    pid_t pid = fork();
    if (pid == 0) {
        execl("/system/bin/setprop", "setprop", "sys.wakeup_on_volume", value, (char *)NULL);
        LOGE("execlp failed: %s", strerror(errno));
        exit(EXIT_FAILURE);
    } else if (pid < 0) {
        LOGE("fork failed: %s", strerror(errno));
    } else {
        wait(NULL);
    }
}

static long long eventTimeMs(const struct timeval* tv) {
    return (long long)tv->tv_sec * 1000LL + (long long)tv->tv_usec / 1000LL;
}

/*
 * Restricts what this fd is woken for. Without it every finger movement delivers a stream of
 * events we throw away, and each one wakes the daemon. EVIOCSMASK is per-client, so this does
 * not affect what Android's own InputReader receives. Unsupported before Linux 4.4, where the
 * ioctl simply fails and we fall back to filtering in userspace.
 */
static void restrictEventMask(int fd, unsigned int type, const unsigned int* codes, size_t count) {
    unsigned char bits[(KEY_MAX + 7) / 8];
    memset(bits, 0, sizeof(bits));
    for (size_t i = 0; i < count; i++) {
        bits[codes[i] / 8] |= (unsigned char)(1 << (codes[i] % 8));
    }

    struct input_mask mask;
    memset(&mask, 0, sizeof(mask));
    mask.type = type;
    mask.codes_size = sizeof(bits);
    mask.codes_ptr = (__u64)(uintptr_t)bits;
    ioctl(fd, EVIOCSMASK, &mask);
}

static void configureTouchDevice(int fd) {
    /* Event timestamps default to CLOCK_REALTIME, which can jump under NTP and produce
       nonsense gaps between taps. */
    int clock_id = CLOCK_MONOTONIC;
    ioctl(fd, EVIOCSCLOCKID, &clock_id);

    static const unsigned int keyCodes[] = { BTN_TOUCH };
    static const unsigned int absCodes[] = { ABS_MT_POSITION_X, ABS_MT_POSITION_Y };
    restrictEventMask(fd, EV_KEY, keyCodes, 1);
    restrictEventMask(fd, EV_ABS, absCodes, 2);
    /* Nothing else is used, including EV_SYN, which is a third of the stream on its own. */
    restrictEventMask(fd, EV_SYN, NULL, 0);
    restrictEventMask(fd, EV_MSC, NULL, 0);
}

static int openTouchDevice() {
    DIR* dir = opendir("/dev/input");
    if (dir == NULL) {
        LOGE("Error opening /dev/input: %s", strerror(errno));
        return -1;
    }

    int found = -1;
    struct dirent* entry;
    while (found < 0 && (entry = readdir(dir)) != NULL) {
        if (strncmp(entry->d_name, "event", 5) != 0) {
            continue;
        }

        char path[PATH_MAX];
        snprintf(path, sizeof(path), "/dev/input/%s", entry->d_name);
        int fd = open(path, O_RDONLY);
        if (fd == -1) {
            continue;
        }

        char name[128] = {0};
        if (ioctl(fd, EVIOCGNAME(sizeof(name) - 1), name) >= 0
                && strstr(name, TOUCH_DEVICE_NAME) != NULL) {
            LOGI("Double tap watching %s (%s)", path, name);
            configureTouchDevice(fd);
            found = fd;
        } else {
            close(fd);
        }
    }

    closedir(dir);
    if (found < 0) {
        LOGE("No input device matching '%s'", TOUCH_DEVICE_NAME);
    }
    return found;
}

static void injectWakeKey() {
    pid_t pid = fork();
    if (pid == 0) {
        execl("/system/bin/input", "input", "keyevent", KEYCODE_WAKEUP, (char *)NULL);
        LOGE("execl input failed: %s", strerror(errno));
        _exit(EXIT_FAILURE);
    } else if (pid < 0) {
        LOGE("fork failed: %s", strerror(errno));
    } else {
        waitpid(pid, NULL, 0);
    }
}

static void drainDoubleTapPipe() {
    char buffer[16];
    while (read(gDoubleTapPipe[0], buffer, sizeof(buffer)) > 0) {
    }
}

/* Wakes the watcher so an arm/disarm takes effect without waiting on a touch. */
static void signalDoubleTapChange() {
    if (gDoubleTapPipe[1] >= 0) {
        char value = 1;
        ssize_t written = write(gDoubleTapPipe[1], &value, 1);
        (void)written;
    }
}

/* Blocks until a socket command arrives, or timeout_ms elapses (-1 to wait forever). */
static void waitForDoubleTapChange(int timeout_ms) {
    struct pollfd pfd;
    pfd.fd = gDoubleTapPipe[0];
    pfd.events = POLLIN;
    if (poll(&pfd, 1, timeout_ms) > 0) {
        drainDoubleTapPipe();
    }
}

_Noreturn static void* doubleTapThread(void* arg) {
    (void)arg;

    int fd = -1;
    long long lastTapTime = -1;
    long long downTime = -1;
    int downX = 0, downY = 0, x = 0, y = 0, movement = 0, tracking = 0;

    while (1) {
        if (!gDoubleTapEnabled) {
            /* Disarmed: close the device so touches cannot wake this thread at all. */
            if (fd >= 0) {
                close(fd);
                fd = -1;
            }
            tracking = 0;
            lastTapTime = -1;
            waitForDoubleTapChange(-1);
            continue;
        }

        if (fd < 0) {
            fd = openTouchDevice();
            if (fd < 0) {
                waitForDoubleTapChange(5000);
                continue;
            }
        }

        struct pollfd pfds[2];
        pfds[0].fd = fd;
        pfds[0].events = POLLIN;
        pfds[1].fd = gDoubleTapPipe[0];
        pfds[1].events = POLLIN;
        if (poll(pfds, 2, -1) < 0) {
            if (errno == EINTR) {
                continue;
            }
            LOGE("Touch device poll failed: %s", strerror(errno));
            close(fd);
            fd = -1;
            continue;
        }
        if (pfds[1].revents & POLLIN) {
            drainDoubleTapPipe();
            continue;
        }
        if (!(pfds[0].revents & POLLIN)) {
            continue;
        }

        /* One syscall per batch rather than per event: a single swipe is hundreds of them. */
        struct input_event events[EVENT_BATCH];
        ssize_t num_read = read(fd, events, sizeof(events));
        if (num_read < (ssize_t)sizeof(struct input_event)) {
            LOGE("Touch device read failed: %s", strerror(errno));
            close(fd);
            fd = -1;
            tracking = 0;
            lastTapTime = -1;
            continue;
        }

        size_t count = (size_t)num_read / sizeof(struct input_event);
        for (size_t i = 0; i < count; i++) {
            const struct input_event* ev = &events[i];

            if (ev->type == EV_ABS) {
                if (ev->code == ABS_MT_POSITION_X) {
                    x = ev->value;
                } else if (ev->code == ABS_MT_POSITION_Y) {
                    y = ev->value;
                }
                if (tracking) {
                    int dx = abs(x - downX);
                    int dy = abs(y - downY);
                    int distance = dx > dy ? dx : dy;
                    if (distance > movement) {
                        movement = distance;
                    }
                }
                continue;
            }

            if (ev->type != EV_KEY || ev->code != BTN_TOUCH) {
                continue;
            }

            long long now = eventTimeMs(&ev->time);
            if (ev->value == 1) {
                /* Position events of a packet arrive before BTN_TOUCH, so x/y are current. */
                downTime = now;
                downX = x;
                downY = y;
                movement = 0;
                tracking = 1;
                continue;
            }

            if (!tracking) {
                continue;
            }
            tracking = 0;

            int isTap = (now - downTime) <= TAP_MAX_DURATION_MS && movement <= TAP_MAX_MOVEMENT;
            if (!isTap) {
                lastTapTime = -1;
            } else if (lastTapTime > 0 && (now - lastTapTime) <= DOUBLE_TAP_MAX_GAP_MS) {
                LOGI("Double tap detected, waking");
                lastTapTime = -1;
                injectWakeKey();
            } else {
                lastTapTime = now;
            }
        }
    }
}

static pthread_mutex_t display_mode_lock = PTHREAD_MUTEX_INITIALIZER;
static char app_display_mode[8];
static int scroll_speed_enabled = 0;
static int scroll_speed_active = 0;
static int regional_clean_bits = 0;

void setAppDisplayMode(const char* value) {
    pthread_mutex_lock(&display_mode_lock);
    snprintf(app_display_mode, sizeof(app_display_mode), "%s", value);
    if (!scroll_speed_active)
        writeToEpdDisplayMode(value);
    pthread_mutex_unlock(&display_mode_lock);
}

/*
 * The vendor composer redraws the changed pixels with a 37-70 frame bridge waveform (a visible
 * flash) whenever the mode number changes. Our patched composer skips that bridge for values
 * carrying this bit; the stock one never reads it. 0x100 and 0x400 are taken: the composer sets
 * 0x100 itself and 0x400 selects 1-bit ordered dithering in Balanced and Smooth.
 */
#define DISPLAY_MODE_NO_TRANSITION 0x800
/*
 * Read only by the lookUpTable hook in the composer's libReadingModeEngine.so replacement: blocks
 * drawn by Speed carrying 0x1000 are cleaned with GC16 (GL16 with 0x2000) after the scroll.
 */
#define DISPLAY_MODE_REGIONAL_CLEAN 0x1000
#define DISPLAY_MODE_REGIONAL_CLEAN_GL16 0x2000

static void writeDisplayModeWithoutTransition(const char* value, int extra_bits) {
    char flagged[8];
    snprintf(flagged, sizeof(flagged), "%d", atoi(value) | DISPLAY_MODE_NO_TRANSITION | extra_bits);
    writeToEpdDisplayMode(flagged);
}

/* Returns 1 when the app's mode was written back and the composer now owes a bridge frame. */
static int restoreAppDisplayModeLocked(void) {
    if (!scroll_speed_active)
        return 0;
    scroll_speed_active = 0;
    if (strcmp(app_display_mode, SPEED_DISPLAY_MODE) == 0)
        return 0;
    if (regional_clean_bits) {
        /*
         * No bridge: the repaint redraws the blocks Speed touched in the app's mode, and once
         * frames stop coming the hook cleans only those blocks with GC16/GL16.
         */
        writeDisplayModeWithoutTransition(app_display_mode, 0);
        return 1;
    }
    /* With the bridge the composer redraws only the pixels Speed left behind: the scroll area. */
    writeToEpdDisplayMode(app_display_mode);
    return 1;
}

/*
 * The composer applies the bridge to the next frame only. After a scroll has settled no frame
 * comes, so SurfaceFlinger repaints the unchanged screen (transaction 1004) to deliver one.
 */
static void requestRepaint(void) {
    pid_t pid = fork();
    if (pid == 0) {
        execl("/system/bin/service", "service", "call", "SurfaceFlinger", "1004", (char *)NULL);
        LOGE("execl failed: %s", strerror(errno));
        exit(EXIT_FAILURE);
    } else if (pid < 0) {
        LOGE("fork failed: %s", strerror(errno));
    } else {
        waitpid(pid, NULL, 0);
    }
}

static void restoreAppDisplayMode(void) {
    pthread_mutex_lock(&display_mode_lock);
    int restored = restoreAppDisplayModeLocked();
    pthread_mutex_unlock(&display_mode_lock);
    if (restored)
        requestRepaint();
}

static void onScrollStarted(void) {
    pthread_mutex_lock(&display_mode_lock);
    /* Until A9 Service has sent the app's mode there is nothing to return to after the scroll. */
    if (scroll_speed_enabled && !scroll_speed_active && app_display_mode[0]) {
        scroll_speed_active = 1;
        if (strcmp(app_display_mode, SPEED_DISPLAY_MODE) != 0)
            writeDisplayModeWithoutTransition(SPEED_DISPLAY_MODE, regional_clean_bits);
    }
    pthread_mutex_unlock(&display_mode_lock);
}

static void onScrollEnded(void) {
    restoreAppDisplayMode();
}

void setScrollSpeedEnabled(int enabled) {
    pthread_mutex_lock(&display_mode_lock);
    scroll_speed_enabled = enabled;
    pthread_mutex_unlock(&display_mode_lock);
    if (!enabled)
        restoreAppDisplayMode();
}

static void setRegionalClean(int variant) {
    static const int bits[] = {
        0,
        DISPLAY_MODE_REGIONAL_CLEAN,
        DISPLAY_MODE_REGIONAL_CLEAN | DISPLAY_MODE_REGIONAL_CLEAN_GL16,
    };
    pthread_mutex_lock(&display_mode_lock);
    regional_clean_bits = bits[variant];
    pthread_mutex_unlock(&display_mode_lock);
}

/* Looked up on every use: reinstalling A9 Service can give it another uid. */
static uid_t a9ServiceUid(void) {
    struct stat info;
    if (stat(A9_SERVICE_DATA_DIR, &info) != 0)
        return (uid_t) -1;
    return info.st_uid;
}

static uid_t peerUid(int client_sockfd) {
    struct ucred cred;
    socklen_t length = sizeof(cred);
    if (getsockopt(client_sockfd, SOL_SOCKET, SO_PEERCRED, &cred, &length) != 0)
        return (uid_t) -1;
    return cred.uid;
}

static void runNetworkCommand(const char* command, const char* const* args, uid_t peer_uid) {
    if (peer_uid == (uid_t) -1 || peer_uid != a9ServiceUid()) {
        LOGE("Refused %s from uid %d", command, (int) peer_uid);
        return;
    }
    int status = network_run(NETWORK_SVC, args, NETWORK_TIMEOUT_MS);
    if (status != 0)
        LOGE("svc for %s ended with %d", command, status);
}

static void answerVersion(int client_sockfd) {
    const char reply[] = DAEMON_VERSION "\n";
    if (write(client_sockfd, reply, sizeof(reply) - 1) < 0)
        LOGE("Version reply failed: %s", strerror(errno));
}

void processCommand(const char* command, int client_sockfd, uid_t peer_uid) {
    const char* const* network_args = network_svc_args(command);
    if (network_args) {
        runNetworkCommand(command, network_args, peer_uid);
    } else if (strcmp(command, "ver") == 0) {
        answerVersion(client_sockfd);
    } else if (strcmp(command, "cm") == 0) {
        epdCommitBitmap();
    } else if (strcmp(command, "r") == 0) {
        epdForceClear();
    } else if (strcmp(command, "c") == 0) {
        setAppDisplayMode("515");
    } else if (strcmp(command, "b") == 0) {
        setAppDisplayMode("513");
    } else if (strcmp(command, "s") == 0) {
        setAppDisplayMode("518");
    } else if (strcmp(command, "p") == 0) {
        setAppDisplayMode(SPEED_DISPLAY_MODE);
    } else if (strcmp(command, "tsc1") == 0) {
        setScrollSpeedEnabled(1);
    } else if (strcmp(command, "tsc0") == 0) {
        setScrollSpeedEnabled(0);
    } else if (strcmp(command, "trc0") == 0 || strcmp(command, "trc1") == 0 ||
               strcmp(command, "trc2") == 0) {
        setRegionalClean(command[3] - '0');
    } else if (strncmp(command, "tsd", 3) == 0) {
        if (valid_number(command + 3))
            touch_monitor_set_settle_ms(atoi(command + 3));
    } else if (strncmp(command, "tsm", 3) == 0) {
        if (valid_number(command + 3))
            touch_monitor_set_max_speed_after_lift_ms(atoi(command + 3));
    } else if (strncmp(command, "stw", 3) == 0) {
        if(valid_number(command+3))
            setWhiteThreshold(command+3);
    } else if (strncmp(command, "stl", 3) == 0) {
        if(valid_number(command+3))
            writeLockscreenProp(command+3);
    } else if (strncmp(command, "stb", 3) == 0) {
        if(valid_number(command+3))
            setBlackThreshold(command+3);
    } else if (strncmp(command, "sco", 3) == 0) {
        if(valid_number(command+3))
            setContrast(command+3);
    } else if (strncmp(command, "smb", 3) == 0) {
        if(valid_number(command+3))
            writeMaxBrightnessProp(command+3);
    } else if (strncmp(command, "wov", 3) == 0) {
        if(valid_number(command+3))
            writeWakeOnVolumeProp(command+3);
    } else if (strncmp(command, "dt", 2) == 0) {
        if(valid_number(command+2)) {
            gDoubleTapEnabled = atoi(command+2) != 0;
            signalDoubleTapChange();
        }
    } else if (strncmp(command, "theme", 5) == 0) {
        int theme_style_index;
        char hex_color[7];
        if (sscanf(command + 5, "%d %6s", &theme_style_index, hex_color) == 2) {
            applyThemeCustomization(theme_style_index, hex_color);
        } else {
            LOGE("Invalid theme command format");
        }
    } else {
        LOGE("Unknown command: %s", command);
    }
}

_Noreturn void setupServer() {
    int server_sockfd, client_sockfd;
    struct sockaddr_un server_addr;
    char buffer[BUFFER_SIZE];
    socklen_t socket_length = sizeof(server_addr.sun_family) + strlen(SOCKET_NAME);

    server_sockfd = socket(AF_UNIX, SOCK_STREAM, 0);
    if (server_sockfd < 0) {
        LOGE("Socket creation failed: %s", strerror(errno));
        exit(EXIT_FAILURE);
    }

    memset(&server_addr, 0, sizeof(server_addr));
    server_addr.sun_family = AF_UNIX;
    strncpy(server_addr.sun_path, SOCKET_NAME, sizeof(server_addr.sun_path) - 1);
    server_addr.sun_path[0] = 0;

    if (bind(server_sockfd, (struct sockaddr*)&server_addr, socket_length) < 0) {
        LOGE("Socket bind failed: %s", strerror(errno));
        close(server_sockfd);
        exit(EXIT_FAILURE);
    }

    if (listen(server_sockfd, 50) < 0) {
        LOGE("Socket listen failed: %s", strerror(errno));
        close(server_sockfd);
        exit(EXIT_FAILURE);
    }

    LOGI("Server started listening.");

    while (1) {
        client_sockfd = accept(server_sockfd, NULL, NULL);
        if (client_sockfd < 0) {
            LOGE("Socket accept failed: %s", strerror(errno));
            continue;
        }
        uid_t peer_uid = peerUid(client_sockfd);

        while (1) {
            memset(buffer, 0, BUFFER_SIZE);
            ssize_t num_read = read(client_sockfd, buffer, BUFFER_SIZE - 1);
            if (num_read > 0) {
                buffer[num_read] = '\0';
                char* cmd = strtok(buffer, "\n");
                while (cmd != NULL) {
                    processCommand(cmd, client_sockfd, peer_uid);
                    cmd = strtok(NULL, "\n");
                }
            } else if (num_read == 0) {
                LOGI("Client disconnected");
                break;
            } else {
                LOGE("Socket read failed: %s", strerror(errno));
                break;
            }
        }

        close(client_sockfd);
    }

    close(server_sockfd);
}

int main(void) {
    signal(SIGHUP, SIG_IGN);
    /* SIGPIPE would otherwise kill the daemon if a client goes away mid-write. */
    signal(SIGPIPE, SIG_IGN);

    if (pipe(gDoubleTapPipe) != 0) {
        LOGE("Failed to create double tap pipe: %s", strerror(errno));
    } else {
        /* Non-blocking read end, so draining it never stalls the watcher. */
        fcntl(gDoubleTapPipe[0], F_SETFL, fcntl(gDoubleTapPipe[0], F_GETFL, 0) | O_NONBLOCK);

        pthread_t doubleTapTid;
        if (pthread_create(&doubleTapTid, NULL, doubleTapThread, NULL) != 0) {
            LOGE("Failed to start double tap thread: %s", strerror(errno));
        } else {
            pthread_detach(doubleTapTid);
        }
    }

    touch_monitor_callbacks callbacks = { onScrollStarted, onScrollEnded, panel_activity_last_update_ms };
    panel_activity_start();
    touch_monitor_start(callbacks);
    setupServer();
    return 0;
}