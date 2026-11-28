# Hisense A9 on Android 16: working notes for a future guide

A draft. Written along the way while moving from the LineageOS 21 GSI (Android 14) to the LineageOS 23.2 GSI (Android 16), 2026-11.

(Russian version: [android16-notes.ru.md](android16-notes.ru.md))

## Starting state of the phone

- Hisense A9 (HLTE556N), Snapdragon 662 (bengal), kernel 4.19.157, Android 11 vendor (VNDK 30, SELinux 30.0).
- Bootloader unlocked, vbmeta with verification disabled.
- LineageOS 21 GSI patched with A9PatchingService, Magisk 30.6 in boot.

## Which GSI fits

What the A9's vendor requires of a GSI:

| Requirement | Why |
|---|---|
| arm64, A/B, **ext4** (not EROFS) | EROFS needs kernel 5.4+, the A9 has 4.19 |
| VNDK v30 in `system_ext/apex` | the vendor HALs are built for Android 11 |
| `system/etc/selinux/mapping/30.0.cil` | without it init cannot assemble the SELinux policy and drops to fastboot |
| TrebleDroid plumbing (`phhsu_daemon`, `vndk.rc`) | the e-ink daemon is started from it |
| signed with the AOSP test key | only then can the patcher patch SystemUI, TrebleApp and Dialer |

What was tested:

| GSI | Key | Result |
|---|---|---|
| MisterZtr LineageOS 23.2 VANILLA-EXT4 (2026-05-24) | personal | **works**, without SystemUI patches |
| Doze-off LineageOS 23.2 / crDroid 12.12 | personal | not tried, the key does not allow the full patch |
| ponces AOSP 16 (2025-06) | personal | not tried |
| TrebleDroid AOSP 16 (ci-20250617) | test | allows the full patch, but old (June 2025) |
| Aizner LineageOS 24.0 (Android 17, 2026-10-29) | test | **does not boot**: no VNDK 30 and no SELinux 30.0; with VNDK v30 and mapping 30.0 added it drops to fastboot right after the logo |

## Building the image with the patcher

The patcher needs Linux (loop mount, `setfattr`). On a Mac, use a Lima VM:

```sh
brew install lima
limactl create --name=a9build --cpus=4 --memory=4 template:ubuntu-lts
limactl start a9build
limactl shell a9build -- sudo apt-get install -y openjdk-17-jre-headless e2fsprogs attr python3 python-is-python3 zipalign apksigner p7zip-full
```

For a daily-driver phone take the **GAPPS** variant (`...-GAPPS-EXT4-GSI`): VANILLA has no Google Play Services, so restored apps get no push notifications (FCM), Google sign-in and the Play Store do not work, and some banking apps do not start. You can move from VANILLA to GAPPS of the same build by flashing just `system`, without `fastboot -w`: they share the signing key. Verified on the A9: apps with their data, Magisk, Vector and settings stayed, and Google services appeared.

The MisterZtr image is hosted on SourceForge. The default server is sometimes very slow (100–300 KB/s); downloading from a specific mirror is faster, for example:

```sh
curl -L -o lineage.7z "https://downloads.sourceforge.net/project/misterztr-gsi/LineageOS/Android%2016/LineageOS-23.2-20260524-VANILLA-EXT4-GSI.7z?use_mirror=altushost-swe"
```

You need apktool **2.x** (3.x has no `apktool b -c`): download `apktool_2.12.1.jar` from GitHub iBotPeaches/Apktool and make a wrapper `/usr/local/bin/apktool`.

```sh
cd system_img_patcher
sudo bash patch_system_img.sh /path/to/LineageOS-23.2-...-VANILLA-EXT4-GSI.img
```

To get your own A9 Service build into the image (for example one with recolouring), put it in the patcher folder as `a9service.apk`.

## Testing an image without flashing (DSU)

DSU installs the image as a temporary system in `/data`; the current system and data are untouched. You need root (Magisk) on the current system.

```sh
adb push system_patched.img /data/local/tmp/a16.img
adb shell su -c 'mv /data/local/tmp/a16.img /data/gsi/a16.img && chcon u:object_r:gsi_data_file:s0 /data/gsi/a16.img'
adb shell su -c 'gsi_tool install --no-reboot --gsi-size <file size in bytes> --userdata-size 8589934592 < /data/gsi/a16.img'
adb shell su -c 'rm /data/gsi/a16.img; gsi_tool enable --single-boot'
adb reboot
```

- Without `chcon` the install fails: `gsid` cannot read files labelled `shell_data_file`.
- Without `--no-reboot`, `gsi_tool` reboots the phone into a permanent (not one-shot) DSU on its own.
- With `--single-boot`, any later reboot returns to the main system.
- If DSU did not finish booting, `gsid` disables it itself on the next boot.
- If the phone dropped to fastboot: `fastboot continue` (sometimes twice) returns to the main system.
- Remove DSU: `adb shell su -c 'gsi_tool wipe'`.
- Leaving a permanent (not `--single-boot`) DSU: in the shade, the "Dynamic System Updates" notification → expand → Restart. `fastboot gsi disable` from fastbootd did not work on the A9.
- In DSU, `su` from adb answered `Permission denied`. The flashed system behaved the same, and the cause turned out not to be DSU (see "Root after flashing").
- If `mv`, `chcon` or `< /data/gsi/...` inside `su -c '...; ...'` fail with `Permission denied` while a single `su -c 'ls /data/gsi'` passes: Magisk sometimes runs a compound command in the `u:r:shell` context instead of `u:r:magisk`. It is more reliable to write the commands to a file, `adb push` it to `/data/local/tmp` and run it as one command: `adb shell su -c 'sh /data/local/tmp/dsu-install.sh'`.
- If the DSU boot failed, the A9 goes not to fastboot but to the stock inkOS recovery with two entries: `recovery` and one written in hieroglyphs. Choose reboot, do not choose a data wipe. Logs of the failed boot are not kept: booting the recovery wipes pstore.
- For adb to work in DSU without a confirmation on the screen, put the key `~/.android/adbkey.pub` into the image as `/system/product/etc/security/adb_keys` (the `/adb_keys` link points to it) with mode 0644 and the label `u:object_r:adb_keys_file:s0`. An image built from source carries an AVB footer with a hash tree: any edit breaks dm-verity and DSU does not boot. First `avbtool erase_footer --image system.img`, then the edit (`debugfs -w`), then `e2fsck -fn`.

## Settings after the first Android 16 boot

1. Settings → System → Developer options → Window animation scale, Transition animation scale, Animator duration scale → Animation off.
2. Settings → System → Gestures → Navigation mode → Gesture navigation.
3. Settings → System → TrebleDroid Settings → Misc features → Disable HW overlays.

Without them: the screen flickers and freezes on an intermediate frame, the camera viewfinder is black, and the A9 menu closes when you touch the bottom bar.

## What works and what does not on Android 16 (MisterZtr 23.2)

Works: e-ink and the refresh modes, A9 Service and the daemon, backlight (brightness and warm light), vibration, the main camera, Wi-Fi, Bluetooth, sound, sensors, the GPS module, the fingerprint reader (HAL), USB/adb, third-party keyboards, mobile data (tested with a t2 SIM, H+), a static AOD with a moon over the last frame (the `ColorFade` shader from the `services.jar` patch; if the screen is turned off right after being turned on, the system skips the fade-out animation and the moon is not drawn — that is Android's behaviour, not a malfunction).

Does not work or not tested:
- front camera: the vendor camera provider crashes;
- SystemUI patches (static lock screen and AOD), call screen backlight: the image is not signed with the test key;
- VoLTE: there is no `ims-caf-u.apk`;
- mobile calls (SIM) and wake on volume key: not tested.

## Own GSI built from source (work in progress)

Goal: an e-ink LineageOS 23.2 with its own signing key, to remove animations and flicker in the system itself instead of patching on top. Base: [dianqk/LineageOS_gsi_HBPC](https://github.com/dianqk/LineageOS_gsi_HBPC) (a build for the Bigme HiBreak), a fork of [MisterZtr/LineageOS_gsi](https://github.com/MisterZtr/LineageOS_gsi) lineage-23.2.

Where to build. AOSP does not build natively on an Apple Silicon Mac. A Lima Linux VM (vz + Rosetta) and an amd64 container with the build environment both work. You need 12 cores, 40 GB of VM memory (a single Soong analysis takes more than 24 GB), 32 GB of swap and about 550 GB of disk, preferably case-sensitive. Rosetta occasionally crashes build tools (Go, clang, aidl, toc) with a segfault. `GODEBUG=asyncpreemptoff=1`, `NINJA_ARGS="-k 0"` and re-running `make` up to five times help: ninja finishes only what is left.

Syncing:
- `repo init --depth=1`, then `repo sync -c --no-tags`. If a project's shallow fetch fails, repo silently downloads all branches with full history, and `.repo` grows by hundreds of gigabytes. Start a long sync so that a dropped session does not kill it (`systemd-run --user`, tmux). Do not delete `tmp_pack_*` while git is working.
- LFS projects (`external/chromium-webview/prebuilt/*`) are left half-downloaded after an interrupted sync. Fix with `git reset --hard && git lfs pull` in each.
- HBPC does not pull `prebuilts/vndk/v28`–`v30`. The A9's Android 11 vendor will not boot without VNDK 30, so they have to be added with a local manifest using the revisions from MisterZtr/treble_manifest.

Patches. HBPC commit `79a37f8` (the combined HiBreak set) removed 75 TrebleDroid/MisterZtr patches: quotas and project_quota on old kernels, `MADV_WIPEONFORK` in bionic for kernels before 4.14, sepolicy 28.0 compatibility, vndklite and others. The Bigme does not need them, but the A9 (kernel 4.19, vendor 11) goes into recovery without them after `/data` is formatted. That commit's parent, `7bf212f`, matches MisterZtr lineage-23.2 exactly, so the removed patches are taken from there (`git show 79a37f8^:<path>`) and applied with `git am`. Besides those, the following are needed from MisterZtr:
- reverts of the removal of `com.android.vndk.v28/v29/v30` (`packages/modules/vndk`): AOSP 16 dropped those APEXes;
- `system/linkerconfig` "Disable vndklite handling";
- `PRODUCT_EXTRA_VNDK_VERSIONS += 30` in `device/phh/treble/base.mk` and `+= 28 29` in the product makefile.

Checking the finished image: `system/system_ext/apex/` must contain `com.android.vndk.v28.apex`–`v34.apex`.

First run through DSU (2026-11-06): the system booted up to the setup wizard. As long as the image has no A9 Service e-ink part, the panel shows only the frames composed by the GPU. At first the screen is black: the setup wizard is dark, and the main window goes to a hardware overlay. From adb:
```sh
adb shell cmd uimode night no
adb shell wm density 360
adb shell settings put global device_provisioned 1
adb shell settings put secure user_setup_complete 1
adb shell settings put global development_settings_enabled 1
adb shell am start -a android.settings.APPLICATION_DEVELOPMENT_SETTINGS
```
Then in Developer options turn on "Disable HW overlays" (`service call SurfaceFlinger 1008` does not work without root, and `adb root` is disabled in the build). The patcher sets density 360 (`ro.sf.lcd_density`), while a clean GSI has 160 and everything is tiny.

## System white/black palette (hisense-a9-palette)

A Magisk module from [Sufixx/hisense-a9-palette](https://github.com/Sufixx/hisense-a9-palette), built from source (`magisk-module/build.sh`; you need the Android build-tools, a JDK and `framework-res.apk` from the phone). No network access and no binaries: a colour overlay through `cmd overlay fabricate`, a "watchdog" on `inotifyd`, the `MONOCHROMATIC` theme style, and a tile outline overlay.

On Android 16 (MisterZtr 23.2):
- system screen backgrounds are pure white (`system_neutral1_50` = `#ffffffff`), text and icons are black;
- quick settings tiles are monochrome;
- **the shade is grey out of the box** (`#bbbbbb`): in Android 16 SystemUI takes its background from `shade_panel_fallback` → `system_accent2_200`, and the notification background from `notification_scrim_fallback` → `system_surface_dim_light` and `notification_scrim_base` → `system_accent1_100`. The palette was made for Android 14 and paints them grey. The fix is to make these three colours white in the module's `eink.xml` (`/data/adb/modules/eink_palette/eink.xml` and the copy `/data/system/eink.xml`) and apply the overlay again:
  ```sh
  for c in system_accent2_200 system_surface_dim_light system_accent1_100; do
    sed -i "s#\(target=\"color/$c\" type=\"0x1c\" value=\"\)0x[0-9a-fA-F]*\"#\10xffffffff\"#" eink.xml
  done
  cmd overlay fabricate --target android --name eink --file /data/system/eink.xml
  ```
- the tiles have no outlines: in Android 16 quick settings are drawn with Compose and do not use `qs_tile_background_shape`;
- the coloured circles next to the items on Settings' main screen remain: their colours are baked into the app;
- on every start A9 Service sets its own scheme (`SPRITZ` etc.) and overwrites `MONOCHROMATIC`; the palette's colours stay on top thanks to the "watchdog".

## Own A9 Service build with recolouring

- An `a9service.apk` with recolouring (colors) is put in the patcher folder and ends up in `/system/priv-app`; no Magisk module is needed to replace it.
- Without root these work: refresh modes, the menu, per-app panel levels (contrast, black, white), theme and accent.
- Recolouring inside apps needs Vector (LSPosed) on top of Magisk with Zygisk. The points it hooks (`VectorDrawable.draw`, `BaseRecordingCanvas.draw*`, `Instrumentation.callApplicationOnCreate`, `WindowManagerGlobal`) are in place in Android 16 with the same signatures.
- The module's scope in Vector is carried over with the `vector-cli` command:
  ```sh
  C=/data/adb/modules/zygisk_vector/cli
  su -c "$C scope ls com.lmqr.ha9_comp_service"          # on the old system
  su -c "$C modules enable com.lmqr.ha9_comp_service"   # on the new one
  su -c "$C scope set com.lmqr.ha9_comp_service com.android.chrome/0 md.obsidian/0 ..."
  ```
- The default colour scheme is "System theme (do not override)": the service no longer overwrites the system theme (it used to set `SPRITZ` by default). A manually chosen scheme works as before.

## Mode change without flicker, and Speed while scrolling

Why it flickers. On the A9 the waveforms are drawn not only by the kernel: there is e-ink logic in the vendor composer `/vendor/bin/hw/vendor.qti.hardware.display.composer-service` (its log, `adb logcat | grep 'SDM.*epd'`, works without root). On every refresh mode change (the low byte of `epd_display_mode`) it runs the changed pixels through a transition waveform of 37–70 frames — that is the visible flicker. That is why opening an app and going "back" flicker when the app has a different mode in A9 Service than the launcher. Separately: in the ink-keyboard, the "clear the screen when the keyboard hides" setting sends a full clear after every hide.

What was done:
- **The composer** is patched (14 bytes): a mode change with bit 0x800 set in the value goes through without the transition waveform; without the bit it behaves as the vendor made it. It is installed by the Magisk module `a9_eink_display`, and the `vendor` partition is not touched. The module from `magisk/a9_eink_composer` takes the composer from the phone itself and patches it during installation, so no Hisense binary is needed in it (test: `A9_COMPOSER_ORIGINAL=<stock composer> sh magisk/tests/patch_composer_test.sh`). The module needs the rule `allow init hal_graphics_composer_default process2 nosuid_transition` in `sepolicy.rule`: module files are mounted from `/data` (nosuid), and without the rule init cannot start the composer in its domain — the screen will not come on. To roll back: `su -c 'touch /data/adb/modules/a9_eink_display/disable'` and reboot, or Magisk safe mode (volume down while booting).
- **The `a9_eink_server` daemon** (`app/external_scripts/root_service/jni`, built with `ndk-build NDK_PROJECT_PATH=. APP_BUILD_SCRIPT=jni/Android.mk APP_ABI=arm64-v8a APP_PLATFORM=android-30`):
  - passively reads the touchscreen (`/dev/input/event3`) and, when a finger moves more than 10 px, turns on Speed with the 0x800 flag — without flicker;
  - follows the composer's log through the logd socket and notices every panel update;
  - after the finger lifts, when the panel has drawn nothing for 0.15 s (but no longer than 0.8 s: the tail of a Chrome fling lasts 1–2.7 s), it returns the app's mode without the flag and asks SurfaceFlinger to redraw the screen (`service call SurfaceFlinger 1004`). The transition waveform runs only over the pixels left over from Speed, so only the scroll area is cleaned;
  - if the finger stays on the screen but the content has been still for 0.4 s, the app's mode is also returned and the scroll area is cleaned; the next finger movement turns Speed on again;
  - the logic is covered by tests: `cc -std=c11 tests/scroll_boost_test.c jni/scroll_boost.c -lm`.
- **The A9 Service menu**: the refresh modes and AOD opacity are solid segmented blocks; the bottom corners of the panel are concentric with the screen corners (the A9 system does not report a radius, 24dp was used); the Colors block is collapsed under an icon next to OFF in the Static AOD Opacity row.
- **A9 Service**: the "Speed While Scrolling" switch (also "Scroll ON/OFF" in the "Refresh mode" row of the floating menu) and the settings "Leave Speed When Still For" (0.15 s) and "Keep Speed After Lifting At Most" (0.8 s). Without the patched composer, entering Speed also flickers, so the mode is off by default.
- **The patcher** puts the new daemon and A9 Service from its folder into the image. The Dialer patch is fixed: apktool decoded it with its built-in old framework, the resource numbers did not match and the rebuild failed; now the image's own `framework-res.apk` is installed before decoding.

Measurements: from the scroll stopping to a clean screen is about 0.6 s (0.15 s of waiting and ~0.45 s for the transition waveform).

## Moving data and flashing

Moving from LineageOS 21 (test keys) to MisterZtr's Lineage 23.2 (his key) is possible only with a data wipe: when flashing over the old system, system apps with a different signature send the phone into a bootloop. The order:

1. A full backup of the partitions through EDL (see `backuprestore.md` in the A9 wiki) — the rollback point.
2. Apps with data: Neo Backup (F-Droid, `com.machiav3lli.backup`) with root.
   - The backup folder is in internal storage, for example `NeoBackup`.
   - Batch → Backup, all user apps, APK + Data.
   - Separately the A9 Service system app (`com.lmqr.ha9_comp_service`): it holds the refresh modes, colours and panel levels.
   - SMS, contacts and the call log are system entries of Neo Backup.
   - You can grant the permissions in advance from a computer, so that the first-run wizard stops only at choosing the folder:
     ```sh
     P=com.machiav3lli.backup
     adb shell su -c "appops set $P GET_USAGE_STATS allow; appops set $P MANAGE_EXTERNAL_STORAGE allow; pm grant $P android.permission.POST_NOTIFICATIONS; dumpsys deviceidle whitelist +$P"
     # root without the Magisk popup (policy=2 — allow permanently):
     adb shell su -c 'U=$(stat -c %u /data/data/com.machiav3lli.backup); magisk --sqlite "REPLACE INTO policies (uid,policy,until,logging,notification) VALUES($U,2,0,1,1)"'
     ```
   - On the A9, a backup of 83 apps (APK + data) took about 4 minutes and 9.9 GB.
   - Banking apps and authenticators will almost certainly ask you to sign in again after restoring: their keys live in hardware-backed storage, which is reset when data is wiped. Export Google Authenticator codes separately before flashing.
3. All internal storage, together with the `NeoBackup` folder, goes to the computer. `fastboot -w` wipes it too. A root archive also keeps `Android/data`:
   ```sh
   adb exec-out su -c 'tar -C /data/media/0 -cf - .' > sdcard.tar
   ```
4. A rollback point without EDL: copy the current partitions to the computer (needs root):
   ```sh
   for p in system_a system_ext_a product_a; do adb exec-out su -c "cat /dev/block/mapper/$p" > $p.img; done
   for p in boot_a vbmeta_a vbmeta_system_a; do adb exec-out su -c "cat /dev/block/by-name/$p" > $p.img; done
   ```
   To restore the old system: `fastboot flash system system_a.img` and so on from fastbootd, then `fastboot -w`.
5. Flashing. `a16_colors.img` is the `system_patched.img` that the patcher produced from MisterZtr's GSI with the colors build of `a9service.apk` (see "Building the image with the patcher"), simply renamed:
   ```sh
   adb reboot fastboot                   # fastbootd
   fastboot flash system a16_colors.img
   fastboot -w                           # the cache error on the A9 is normal, the data is wiped
   fastboot reboot
   ```
   The first boot takes about 2 minutes. Magisk lives in boot, flashing system does not touch it.

## Root after flashing

1. Install the Magisk app of the same version (`adb install Magisk.apk`), open it, agree to "Requires additional setup" — the phone reboots.
2. If `adb shell su` answers `Permission denied`: Magisk → Superuser → "[SharedUID] Shell" — turn it on. The first root request from adb that goes unanswered on the screen is remembered by Magisk as a denial.
3. Zygisk and Vector:
   ```sh
   adb shell su -c "magisk --sqlite \"REPLACE INTO settings (key,value) VALUES('zygisk',1)\""
   adb push Vector-v2.2-3080-Release.zip /data/local/tmp/
   adb shell su -c 'magisk --install-module /data/local/tmp/Vector-v2.2-3080-Release.zip'
   adb reboot
   ```
4. The system language without the setup wizard: `adb shell su -c 'setprop persist.sys.locale ru-RU'` and a reboot.

## Restoring data

1. Internal storage from the archive (without `Android/`, Neo Backup will restore the app data):
   ```sh
   adb shell su -c 'toybox tar -C /data/media/0 -xf - --exclude=./Android --exclude=./Android/*' < sdcard.tar
   ```
   Then owner `1023:1023`, permissions 2775/664 and the same SELinux label as `DCIM` (`media_rw_data_file` with the MediaProvider categories).
2. Neo Backup on the new system: install it again, grant the permissions and root with the same commands, and in the wizard point to the same `NeoBackup` folder.
3. Restore → Blocklist: tick **Magisk** and **Neo Backup** (do not restore them: Magisk would overwrite the current root settings, and Neo Backup must not restore itself). Then select all APKs and data → Restore. On the A9, 81 apps were restored in about 11 minutes, and the data came back with the right owners.
4. A9 Service settings (if you saved `shared_prefs` separately): stop the app, copy `shared_prefs` into `/data/data/com.lmqr.ha9_comp_service/`, `chown` it to the app's uid, `restorecon -R`, then turn the accessibility service off and on again:
   ```sh
   S=com.lmqr.ha9_comp_service/.A9AccessibilityService
   adb shell "settings put secure enabled_accessibility_services ''; settings put secure enabled_accessibility_services $S"
   ```
5. Vector: `modules enable` and `scope set` (see "Own A9 Service build with recolouring"). After that the module loads into the apps in the scope (`vector-cli log cat` → `Loading class ...RecolorModule`).
6. SMS and the call log (optional): in Neo Backup turn on Settings → Advanced → Enable special backups and restart the app. For the duration of the SMS restore make Neo Backup the default SMS app (`cmd role add-role-holder --user 0 android.app.role.SMS com.machiav3lli.backup`), then give it back to `com.android.messaging`. Restore only `special.smsmms.json` and `special.calllogs.json`: the other special entries (accounts, wifi, bluetooth, fingerprint) can cause a bootloop on a different Android version.
7. On a fresh install Neo Backup has "Restore with all permissions" turned off: the restored apps will ask for permissions themselves on first launch.
