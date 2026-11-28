# E-ink LineageOS 23.2 (Android 16) for the Hisense A9

A `system` image for the Hisense A9 (HLTE556N) based on the LineageOS 23.2 GSI, built from source, with e-ink tweaks.

Download: [release eink-gsi-20261108.2](https://github.com/AndreyGladkov/A9PatchingService/releases/tag/eink-gsi-20261108.2) — image `a9-eink-lineage-23.2-20261108.2.img.xz`, module `a9_eink_composer-v5.zip`, `SHA256SUMS`. The module's source is in [`magisk/a9_eink_composer`](../magisk/a9_eink_composer).

(Russian version: [eink-gsi.ru.md](eink-gsi.ru.md))

## Disclaimer

This build was made with the help of an LLM (an AI assistant): the code and patches were written together with it, and I tested them on my own A9. It is an unofficial hobby build and is not affiliated with LineageOS, Hisense or Google. Flashing wipes your data and can leave the phone unable to boot. Everything is provided "as is", without any warranty: you use it at your own risk, and the author is not responsible for damage, data loss or a bricked phone.

## What's new in 20261108.2

- **VoLTE.** Calls over LTE go through IMS and no longer drop the phone to 3G for the duration of the call, so they work where 3G has already been switched off. The carrier configuration in the GSI marks VoLTE as unavailable for some carriers (t2 among them); the image removes that restriction. VoLTE can be turned off with the switch in the SIM settings.

## What's new since 2026-11-07

- **SMS and calls over LTE.** On LTE the A9's modem registers with IMS itself, and the GSI had no IMS service for Qualcomm, so SMS were neither sent nor received. The image now carries the IMS service from the A9's own firmware (L2037.6.04.06.00) and the IMS access point.
- **LTE is allowed by default.** Previously a clean install allowed only 2G/3G.
- **Status bar adapted to e-ink.** Battery as a percentage; the empty signal bars are dots instead of semi-transparent grey bars, which e-ink turned into "grit".
- **Golos Text font** in the UI instead of Roboto and Google Sans Flex.
- The search field in Settings keeps its 2dp outline while you type.
- **Backlight warmth** in the floating menu: A9 Service 3.8.1-colors.4 added a cold-to-warm slider to the Night light row.

## What's inside

- LineageOS 23.2 with Google services (GAPPS), build of 2026-11-08.
- The e-ink UI from [LineageOS_gsi_HBPC](https://github.com/dianqk/LineageOS_gsi_HBPC): flat surfaces with black borders, no animations, static gestures, lock screen and shade.
- A monochrome theme by default, including in the setup wizard.
- A9 Service ([A9PatchingService](https://github.com/AndreyGladkov/A9PatchingService), branch `eink-android16-scroll-menu`): per-app refresh modes, the A9 buttons, backlight, AOD, the floating menu, Speed while scrolling.
- The Golos Text font and monochrome emoji (Noto Emoji): colour emoji turn into grey blotches on e-ink.
- The IMS service for Qualcomm (`org.codeaurora.ims`) from the stock Hisense A9 firmware, for SMS over LTE. The patcher takes it from the `stock_ims/` folder next to [`patch_system_img.py`](../app/external_scripts/system_img_patcher/patch_system_img.py); those files are not in git.
- Status bar icons without semi-transparent parts: overlays from [`system_img_patcher/overlays`](../app/external_scripts/system_img_patcher/overlays).

## Requirements

- A Hisense A9 (HLTE556N) with an unlocked bootloader.
- The `vendor` partition as Hisense shipped it: Android 11, build L2037. You do not need to go back to the stock firmware: the GSI replaces only `system`, so if the phone currently runs another GSI (for example LineageOS 21 by damianmqr), its vendor is still the stock one. To check: `adb shell getprop ro.vendor.build.fingerprint` must contain `HLTE556N:11` and `L2037`.
- vbmeta verification disabled: the image is not AVB-signed. If you have already installed any GSI on the A9, this is done; if not, run once from fastboot: `fastboot flash vbmeta --disable-verity --disable-verification vbmeta.img` (`vbmeta.img` comes from the stock firmware).
- `adb` and `fastboot` (Android SDK Platform-Tools) on your computer.

## Installation

**All data on the phone will be erased**, internal storage included. Save everything you need first.

1. Verify the archive and unpack it:
   ```sh
   shasum -a 256 -c SHA256SUMS
   xz -dk a9-eink-lineage-23.2-20261108.2.img.xz
   ```
2. Reboot the phone into fastbootd and flash `system`:
   ```sh
   adb reboot fastboot
   fastboot flash system a9-eink-lineage-23.2-20261108.2.img
   fastboot -w
   fastboot reboot
   ```
   The error `Erasing 'cache' FAILED (Partition doesn't exist)` is normal on the A9.
3. The first boot takes about 2 minutes. Then go through the setup wizard.
4. **Reboot the phone once after the setup wizard**: the IMS service connects from the second boot, and until then SMS over LTE and VoLTE do not work.
5. A9 Service turns itself on. If it is not listed under Settings → Accessibility, enable it there.

Root is installed separately (Magisk in `boot`) and is not needed for the build to work.

## No flicker when changing mode

On the A9 the flicker when the refresh mode changes comes from the vendor composer. The build does not change it, so without a fix, entering and leaving Speed while scrolling flickers with a transition waveform.

The Magisk module `a9_eink_composer-v5.zip` takes the composer from your phone and patches 14 bytes in it: the mode change flagged by "Speed while scrolling" goes through without the transition waveform. Manual mode switches and per-app modes stay as the vendor made them. The module contains no Hisense binaries. If the composer on your phone is a different build, the module refuses to install and changes nothing.

1. Install Magisk.
2. Magisk → Modules → "Install from storage" → `a9_eink_composer-v5.zip`, reboot.
3. In the A9 Service floating menu, turn on **Scroll** in the Refresh mode row.

To roll back: disable the module in Magisk and reboot. If the screen does not come on after installing, boot into Magisk safe mode (hold "volume down" while booting): the modules are disabled.

## If it does not boot

When a boot fails, the A9 opens the stock recovery. Choose only reboot, **never choose wipe**. You can go back by flashing the previous `system` image the same way from fastbootd.

## Updates

The image is signed with the key of the build's author. Later versions of this same build are installed with a single `fastboot flash system`, without `fastboot -w`, and your data is kept. Update this way from versions 2026-11-07 and 20261108; the battery stays an icon until you choose Settings → System → Status bar → Battery style → "Text": that default only applies on a clean install. Switching from any other firmware to this one and back requires wiping data.

## Credits and licences

LineageOS, TrebleDroid and [MisterZtr](https://github.com/MisterZtr), [dianqk](https://github.com/dianqk/LineageOS_gsi_HBPC) (HBPC), [damianmqr](https://github.com/damianmqr) (A9PatchingService). The Golos Text and Noto Emoji fonts are under the SIL Open Font License 1.1. The IMS service and its libraries are closed Hisense files, taken unchanged from the stock A9 firmware.
