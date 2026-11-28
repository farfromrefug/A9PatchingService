from smali_patcher import *
import base64
import glob
import hashlib
import sys
import re
import os
import shutil
import struct
import subprocess
import xml.etree.ElementTree as ET
import zipfile
import logging

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

def exit_now(err_code):
    if err_code != 0:
        logging.error(f"Exiting with error code: {err_code}")
    sys.exit(err_code)

class MountImage:
    """Context manager for mounting and unmounting a system image."""

    def __init__(self, image_path, mount_point):
        self.image_path = image_path
        self.mount_point = mount_point

    def __enter__(self):
        run_command(f'mount -o loop,rw "{self.image_path}" {self.mount_point}')
        logging.info(f"Mounted {self.image_path} to {self.mount_point}")
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        run_command(f'umount {self.mount_point}')
        logging.info(f"Unmounted {self.image_path} from {self.mount_point}")

ANDROID_14_SDK = 34
WAKE_REASON_POWER_BUTTON = 1
VIBRATION_SCALE_BOOST = 0.3

def certificate_sha256(pem_path):
    with open(pem_path, "r") as file:
        pem = file.read()
    der_base64 = "".join(line for line in pem.splitlines() if line and not line.startswith("-----"))
    return hashlib.sha256(base64.b64decode(der_base64)).hexdigest()

def gsi_signed_with_platform_key(framework_res_path):
    certificates = run_command(f'apksigner verify --print-certs "{framework_res_path}"', quiet = True)
    signer_digests = re.findall(r"certificate SHA-256 digest: ([0-9a-f]{64})", certificates)
    return certificate_sha256("../platform.x509.pem") in signer_digests

def float_bits(value):
    return hex(struct.unpack('>I', struct.pack('>f', value))[0])

def read_system_sdk(build_prop_path):
    with open(build_prop_path, "r") as file:
        for line in file:
            if line.startswith("ro.build.version.sdk="):
                return int(line.split("=", 1)[1])
    raise ValueError(f"ro.build.version.sdk not found in {build_prop_path}")

keep_scale_count = 0
# Patches this fork leaves off: volume key wake and the brightness flip are handled by the
# daemon and the settings app instead, and the stock ColorFade off animation is kept as is.
PATCH_VOLUME_WAKE = False
PATCH_COLOR_FADE_OFF_ANIMATOR = False

def patch_OverrideAnimatorScale(instruction):
    global keep_scale_count
    registers = instruction.get_n_free_registers(1)
    instruction.expand_before([
        f'const {registers[0]}, 0x3f800000',
        f'invoke-virtual {{{instruction.registers[0]}, {registers[0]}}}, {instruction.class_name}->overrideDurationScale(F)V',
    ])
    keep_scale_count += 1

def patch_services_jar():
    def add_pattern_to_initrc(property_name, property_value, pattern_seq, pattern_loop, do_open=False):
        with open("../d/system/etc/init/vndk.rc", "a") as init_file:
            init_file.write(f'\non property:{property_name}={property_value}\n')

            if not do_open:
                init_file.write('write /sys/class/leds/vibrator/reg "0x13 0x00"\n')

            for i, val in enumerate(pattern_seq):
                real_val = val if " " in val else f'0x{i:02x} {val}'
                init_file.write(f'write /sys/class/leds/vibrator/seq "{real_val}"\n')

            for i, val in enumerate(pattern_loop):
                real_val = val if " " in val else f'0x{i:02x} {val}'
                init_file.write(f'write /sys/class/leds/vibrator/loop "{real_val}"\n')

            if do_open:
                init_file.write('write /sys/class/leds/vibrator/reg "0x13 0x0f"\n')

    def get_smali_for_property_set(register1, register2, property_name, property_value):
            return [
                f'const-string {register1}, "{property_name}"',
                f'const-string {register2}, "{property_value}"',
                f'invoke-static {{{register1}, {register2}}}, Landroid/os/SystemProperties;->set(Ljava/lang/String;Ljava/lang/String;)V',
            ]

    def load_vibration_caller_info(method, register):
        package = method.parent.base_dir
        if 'SingleVibrationSession' in method.details.parameters:
            return [
                f'invoke-virtual {{p1}}, {package}/SingleVibrationSession;->getCallerInfo(){package}/VibrationSession$CallerInfo;',
                f'move-result-object {register}',
            ], f'{package}/VibrationSession$CallerInfo;'
        return [
            f'iget-object {register}, p1, {package}/Vibration;->callerInfo:{package}/Vibration$CallerInfo;',
        ], f'{package}/Vibration$CallerInfo;'

    def patch_scaleLevelToScaleFactor(method):
        new_method = SmaliMethod(method.header, method.parent)
        new_method.name = "tempScaleLevelToScaleFactor"
        method.parent.items.append(('method', new_method))
        method.name = "originalScaleLevelToScaleFactor"
        new_method.add_instruction('.locals 1')
        for instruction in [
            f'invoke-virtual {{p0, p1}}, {method.parent.class_name}->originalScaleLevelToScaleFactor(I)F',
            'move-result v0',
            'mul-float v0, v0, v0',
            f'const p1, {float_bits(VIBRATION_SCALE_BOOST)}',
            'add-float v0, v0, p1',
            'return v0',
        ]:
            new_method.add_instruction(instruction)

    invokeVibrationLocked = None
    def extract_invokeVibrationLocked(instruction):
        nonlocal invokeVibrationLocked
        invokeVibrationLocked = instruction

    def patch_startVibrationLocked(method):
        add_pattern_to_initrc(
            "sys.linevibrator_on", "1",
            pattern_seq = ["0x04", "0x04", "0x04", "0x04", "0x04", "0x05", "0x05", "0x05"],
            pattern_loop = ["0x0e", "0x0e", "0x0e", "0x0e", "0x0e", "0x0e", "0x0e", "0x0e"],
            do_open = True
        )
        add_pattern_to_initrc(
            "sys.linevibrator_on", "2",
            pattern_seq = ["0x04", "0x05", "0x04", "0x04", "0x04", "0x05", "0x05", "0x05"],
            pattern_loop = ["0x05", "0x05", "0x0e", "0x0e", "0x0e", "0x0e", "0x0e", "0x0e"],
            do_open = False
        )
        add_pattern_to_initrc(
            "sys.linevibrator_on", "3",
            pattern_seq = ["0x01", "0x00"],
            pattern_loop = ["0x00", "0x00 0x00"],
            do_open=False
        )
        new_method = SmaliMethod(method.header, method.parent)
        new_method.name = "tempStartVibrationLocked"
        method.parent.items.append(('method', new_method))
        method.name = "originalStartVibrationLocked"
        new_method.add_instruction('.locals 5')
        load_caller_info, caller_info_class = load_vibration_caller_info(method, 'v0')
        for instruction in load_caller_info + [
            f'iget-object v0, v0, {caller_info_class}->attrs:Landroid/os/VibrationAttributes;',
            'invoke-virtual {v0}, Landroid/os/VibrationAttributes;->getUsage()I',
            'move-result v0',
            'const/16 v1, 0x0',
            'if-eq v0, v1, :usage_unknown',
            'const/16 v1, 0x11',
            'if-eq v0, v1, :usage_alarm',
            'const/16 v1, 0x21',
            'if-eq v0, v1, :usage_ringtone',
            'const/16 v1, 0x31',
            'if-eq v0, v1, :usage_notification',
            'const/16 v1, 0x41',
            'if-eq v0, v1, :usage_communication_request',
            'const/16 v1, 0x12',
            'if-eq v0, v1, :usage_touch',
            'const/16 v1, 0x22',
            'if-eq v0, v1, :usage_physical_emulation',
            'const/16 v1, 0x32',
            'if-eq v0, v1, :usage_hardware_feedback',
            'const/16 v1, 0x42',
            'if-eq v0, v1, :usage_accessibility',
            ':usage_unknown',
            ':usage_alarm',
            ':usage_ringtone',
            ':usage_communication_request',
            ':try_start_ring',
        ] + get_smali_for_property_set('v0', 'v1', 'sys.linevibrator_on', '1') + [
            ':try_end_ring',
            '.catchall {:try_start_ring .. :try_end_ring} :catch_all_usage',
            ':usage_notification',
            ':try_start_notif',
        ] + get_smali_for_property_set('v0', 'v1', 'sys.linevibrator_on', '1') + [
            ':try_end_notif',
            '.catchall {:try_start_notif .. :try_end_notif} :catch_all_usage',
            'goto :usage_end',
            ':usage_touch',
            ':usage_physical_emulation',
            ':usage_hardware_feedback',
            ':usage_accessibility',
            ':try_start_touch',
        ] + get_smali_for_property_set('v0', 'v1', 'sys.linevibrator_on', '2') + [
            ':try_end_touch',
            '.catchall {:try_start_touch .. :try_end_touch} :catch_all_usage',
            'goto :usage_end',
            ':catch_all_usage',
            'move-exception v0',
            'const-string v1, "Vibration Error"',
            'const-string v2, "Exception while writing to file"',
            'invoke-static {v1, v2, v0}, Landroid/util/Log;->e(Ljava/lang/String;Ljava/lang/String;Ljava/lang/Throwable;)I',
            ':usage_end',
            f'invoke{invokeVibrationLocked.modifier} {{p0, p1}}, {method.parent.class_name}->{method.name}({method.parameters}){method.return_type}',
            'move-result-object v0',
            'return-object v0',
        ]:
            new_method.add_instruction(instruction)


    def patch_updatePowerStateInternal(instruction):
        max_brightness_value = "0x44fa0000"
        registers = instruction.next.get_n_free_registers(6)
        instruction.expand_after([
            f'iget-object {registers[0]}, p0, {instruction.class_name}->mCdsi:Lcom/android/server/display/color/ColorDisplayService$ColorDisplayServiceInternal;',
            f'if-eqz {registers[0]}, :cdsi_not_init',
            f'invoke-virtual {{{registers[0]}}}, Lcom/android/server/display/color/ColorDisplayService$ColorDisplayServiceInternal;->getColorTemperature()F',
            f'move-result {registers[1]}',

            f'iget {registers[2]}, p0, {instruction.class_name}->mChangedBrightnessValue:F',
            f'const-string {registers[3]}, "sys.linevibrator_touch"',
            f'invoke-static {{{registers[3]}}}, Landroid/os/SystemProperties;->get(Ljava/lang/String;)Ljava/lang/String;',
            f'move-result-object {registers[3]}',
            ":try_number_type_start",
            f"invoke-static {{{registers[3]}}}, Ljava/lang/Integer;->parseInt(Ljava/lang/String;)I",
            f"move-result {registers[3]}",
            ":try_number_type_end",
            ".catchall {:try_number_type_start .. :try_number_type_end} :catch_wrong_number",
            f"if-gez {registers[3]}, :skip_zero",
            f"const {registers[3]}, 0x0",
            ":skip_zero",
            f"const {registers[4]}, {hex(2201)}",
            f"if-ge {registers[3]}, {registers[4]}, :catch_wrong_number",
            f'int-to-float {registers[3]}, {registers[3]}',
            'goto :on_valid_number',
            ':catch_wrong_number',
            f'const {registers[3]}, {max_brightness_value}',
            ':on_valid_number',
            f'mul-float {registers[2]}, {registers[2]}, {registers[3]}', # registers[2] = mChangedBrightnessValue * MAX

            f'mul-float {registers[4]}, {registers[2]}, {registers[1]}', # registers[4] = mChangedBrightnessValue * MAX * getColorTemperature()F
            f'float-to-int {registers[4]}, {registers[4]}',

            f'const {registers[5]}, 0x3f800000', # 1.0f
            f'sub-float {registers[5]}, {registers[5]}, {registers[1]}', # registers[5] = 1.0f - getColorTemperature()F
            f'mul-float {registers[5]}, {registers[2]}, {registers[5]}', # registers[5] = mChangedBrightnessValue * MAX * (1.0f - getColorTemperature()F)
            f'float-to-int {registers[5]}, {registers[5]}',

            f'new-instance {registers[1]}, Ljava/lang/StringBuilder;',
            f'invoke-direct {{{registers[1]}}}, Ljava/lang/StringBuilder;-><init>()V',
            f'invoke-virtual {{{registers[1]}, {registers[4]}}}, Ljava/lang/StringBuilder;->append(I)Ljava/lang/StringBuilder;',
            f'invoke-virtual {{{registers[1]}}}, Ljava/lang/StringBuilder;->toString()Ljava/lang/String;',
            f'move-result-object {registers[1]}',
            f'const-string {registers[0]}, "sys.linevibrator_short"',
            f'invoke-static {{{registers[0]}, {registers[1]}}}, Landroid/os/SystemProperties;->set(Ljava/lang/String;Ljava/lang/String;)V',

            f'new-instance {registers[1]}, Ljava/lang/StringBuilder;',
            f'invoke-direct {{{registers[1]}}}, Ljava/lang/StringBuilder;-><init>()V',
            f'invoke-virtual {{{registers[1]}, {registers[5]}}}, Ljava/lang/StringBuilder;->append(I)Ljava/lang/StringBuilder;',
            f'invoke-virtual {{{registers[1]}}}, Ljava/lang/StringBuilder;->toString()Ljava/lang/String;',
            f'move-result-object {registers[1]}',
            f'const-string {registers[0]}, "sys.linevibrator_open"',
            f'invoke-static {{{registers[0]}, {registers[1]}}}, Landroid/os/SystemProperties;->set(Ljava/lang/String;Ljava/lang/String;)V',
            f':cdsi_not_init',
        ])

    def patch_onColorTemperatureChanged(method):
        registers = method.first_instruction.next.get_n_free_registers(7)
        method.first_instruction.expand_after([
             f'invoke-virtual {{p0}}, {method.parent.class_name}->isActivated()Z',
             f'move-result {registers[0]}',
             f'if-nez {registers[0]}, :cond_activated_int',
             f'const {registers[1]}, 0x3f800000',
             'goto :return_value_int',
             ':cond_activated_int',
             f'move {registers[1]}, p1',
             f'const {registers[0]}, 0x457f2000',
             f'const {registers[2]}, 0x45224000',
             f'int-to-float {registers[3]}, {registers[1]}',
             f'sub-float {registers[3]}, {registers[3]}, {registers[2]}',
             f'sub-float {registers[0]}, {registers[0]}, {registers[2]}',
             f'div-float {registers[1]}, {registers[3]}, {registers[0]}',
             ':return_value_int',

             f'const-string {registers[3]}, "sys.linevibrator_short"',
             f'invoke-static {{{registers[3]}}}, Landroid/os/SystemProperties;->get(Ljava/lang/String;)Ljava/lang/String;',
             f'move-result-object {registers[3]}',
             f'invoke-static {{{registers[3]}}}, Ljava/lang/Integer;->parseInt(Ljava/lang/String;)I',
             f'move-result {registers[3]}',

             f'const-string {registers[4]}, "sys.linevibrator_open"',
             f'invoke-static {{{registers[4]}}}, Landroid/os/SystemProperties;->get(Ljava/lang/String;)Ljava/lang/String;',
             f'move-result-object {registers[4]}',
             f'invoke-static {{{registers[4]}}}, Ljava/lang/Integer;->parseInt(Ljava/lang/String;)I',
             f'move-result {registers[4]}',

             f'add-int {registers[5]}, {registers[3]}, {registers[4]}', # total_brightness = white + yellow

             f'int-to-float {registers[6]}, {registers[5]}',
             f'mul-float {registers[6]}, {registers[6]}, {registers[1]}',
             f'float-to-int {registers[6]}, {registers[6]}',

             f'new-instance {registers[2]}, Ljava/lang/StringBuilder;',
             f'invoke-direct {{{registers[2]}}}, Ljava/lang/StringBuilder;-><init>()V',
             f'invoke-virtual {{{registers[2]}, {registers[6]}}}, Ljava/lang/StringBuilder;->append(I)Ljava/lang/StringBuilder;',
             f'invoke-virtual {{{registers[2]}}}, Ljava/lang/StringBuilder;->toString()Ljava/lang/String;',
             f'move-result-object {registers[2]}',
             f'const-string {registers[1]}, "sys.linevibrator_short"',
             f'invoke-static {{{registers[1]}, {registers[2]}}}, Landroid/os/SystemProperties;->set(Ljava/lang/String;Ljava/lang/String;)V',

             f'new-instance {registers[2]}, Ljava/lang/StringBuilder;',
             f'invoke-direct {{{registers[2]}}}, Ljava/lang/StringBuilder;-><init>()V',
             f'sub-int {registers[5]}, {registers[5]}, {registers[6]}',
             f'invoke-virtual {{{registers[2]}, {registers[5]}}}, Ljava/lang/StringBuilder;->append(I)Ljava/lang/StringBuilder;',
             f'invoke-virtual {{{registers[2]}}}, Ljava/lang/StringBuilder;->toString()Ljava/lang/String;',
             f'move-result-object {registers[2]}',
             f'const-string {registers[1]}, "sys.linevibrator_open"',
             f'invoke-static {{{registers[1]}, {registers[2]}}}, Landroid/os/SystemProperties;->set(Ljava/lang/String;Ljava/lang/String;)V',
        ])

    def patch_ColorDisplayServiceInternal(smali_file):
        base_class = smali_file.smali_class.class_name.split('$')[0]
        smali_file.smali_class.items.append((
            'method',
            SmaliMethod(
                '.method public getColorTemperature()F',
                smali_file.smali_class,
                initial_instructions = [
                    '.locals 4',
                    f'iget-object v0, p0, {smali_file.smali_class.class_name}->this$0:{base_class};',
                    f'invoke-static {{v0}}, {base_class};->-$$Nest$fgetmNightDisplayTintController({base_class};){base_class}$NightDisplayTintController;',
                    'move-result-object v0',
                    f'invoke-virtual {{v0}}, {base_class}$NightDisplayTintController;->isActivated()Z',
                    'move-result v1',
                    'if-nez v1, :cond_activated',
                    'const v0, 0x3f800000',
                    'goto :return_value',
                    ':cond_activated',
                    f'invoke-virtual {{v0}}, {base_class}$NightDisplayTintController;->getColorTemperature()I',
                    'move-result v0',
                    'const v1, 0x457f2000',
                    'const v2, 0x45224000',
                    'int-to-float v3, v0',
                    'sub-float v3, v3, v2',
                    'sub-float v1, v1, v2',
                    'div-float v0, v3, v1',
                    ':return_value',
                    'return v0',
                ]
            )
        ))
    ev_pattern = re.compile(r"[^{]{([^}{]*)}[^}]")
    def format_eval(string, **kwargs):
        all_matches = ev_pattern.findall(string)
        string = string.replace("{{", "{").replace("}}", "}")
        for match in all_matches:
            string = string.replace(f'{{{match}}}', str(eval(match, {'abs': abs, 'round': round, 'pow': pow, 'int': int, 'float': float, 'max': max, 'min': min, 'sum': sum}, kwargs)))
        return string

    def get_shader_variant(shader_name, centered=False, opacity = 0.91, bg_opacity = 0.0, mix_color = 0.0):
        with open(f'../shaders/{shader_name}.frag', 'r') as f:
            content = f.read()
        radius = 0.25 if centered else 0.04
        center_x = 0.5 if centered else round(1 - radius - 0.04, 3)
        center_y = 1.0 if centered else round(2 - radius - 0.04, 3)
        op_name = str(opacity).replace('.', '_')
        return format_eval(content, center_x = center_x, center_y = center_y, opacity = opacity, radius = radius, bg_opacity = bg_opacity, mix_color = mix_color, bg_mix_color = 1.0 - mix_color)

    shaders = [get_shader_variant(name, centered, opacity, bg_opacity, mix_color) for name in ["color_fade_frag", "color_fade_frag_pause"] for centered in [True, False] for opacity in [0.91, 0.5, 0.15] for bg_opacity in [1.0, 0.6, 0.2, 0.0] for mix_color in [1.0, 0.0] ]
    def find_resource_id(public_xml_path, resource_name, resource_type):
        tree = ET.parse(public_xml_path)
        root = tree.getroot()

        for public_elem in root.findall('public'):
            if public_elem.attrib.get('name') == resource_name and public_elem.attrib.get('type') == resource_type:
                return public_elem.attrib.get('id')

        return None

    def patch_ColorFadeInit(method):
        registers = method.first_instruction.next.get_n_free_registers(3)
        static_shader_list_smali = [
           f"const {registers[0]}, {hex(len(shaders))}",
           f"new-array {registers[1]}, {registers[0]}, [Ljava/lang/String;",
        ]
        for i, shader in enumerate(shaders):
            escaped_shader = "\"" + repr(shader)[1:-1] + "\""
            static_shader_list_smali.extend([
                f"const-string {registers[0]}, {escaped_shader}",
                f"const {registers[2]}, {hex(i)}",
                f"aput-object {registers[0]}, {registers[1]}, {registers[2]}",
            ])
        static_shader_list_smali.append(f"sput-object {registers[1]}, {method.parent.class_name}->SHADER_LIST:[Ljava/lang/String;")
        method.first_instruction.expand_after(static_shader_list_smali)

    def patch_readFile(method):
        framework_res_apk_path = None
        for root, dirs, files in os.walk("../d"):
            for file in files:
                if file == 'framework-res.apk':
                    framework_res_apk_path =  os.path.join(root, file)

        if framework_res_apk_path is None:
            logging.error("framework-res.apk not found.")
            exit_now(1)
        try:
            output_folder = 'decompiled_framework_res'
            os.makedirs(output_folder, exist_ok=True)
            subprocess.run(['apktool', 'd', "--no-src", framework_res_apk_path, '-o', output_folder, '-f'], check=True)

            public_xml_path = os.path.join(output_folder, 'res', 'values', 'public.xml')

            resource_id = find_resource_id(public_xml_path, 'color_fade_frag', 'raw')
            if not resource_id:
                logging.error("Shader resource not found.")
                exit_now(1)
        except subprocess.CalledProcessError:
            resource_id = "0x01100002"
            logging.warning("Couldn't extract framework-res! Hardcoding resource id for shader to 0x01100002, this may break static AoD!")
        registers = method.first_instruction.get_n_free_registers(2)
        method.first_instruction.expand_after([
            f"const {registers[0]}, {resource_id}",
            f"if-ne p2, {registers[0]}, :other_resource",
            f"const-string {registers[0]}, \"sys.linevibrator_type\"",
            f"invoke-static {{{registers[0]}}}, Landroid/os/SystemProperties;->get(Ljava/lang/String;)Ljava/lang/String;",
            f"move-result-object {registers[0]}",
            ":try_number_type_start",
            f"invoke-static {{{registers[0]}}}, Ljava/lang/Integer;->parseInt(Ljava/lang/String;)I",
            f"move-result {registers[0]}",
            ":try_number_type_end",
            ".catchall {:try_number_type_start .. :try_number_type_end} :catch_number_type",
            f"if-ltz {registers[0]}, :catch_number_type",
            f"const {registers[1]}, {hex(len(shaders))}",
            f"if-ge {registers[0]}, {registers[1]}, :catch_number_type",
            f"sget-object {registers[1]}, {method.parent.class_name}->SHADER_LIST:[Ljava/lang/String;",
            f"aget-object {registers[0]}, {registers[1]}, {registers[0]}",
            f"return-object {registers[0]}",
            ":catch_number_type",
            f"sget-object {registers[1]}, {method.parent.class_name}->SHADER_LIST:[Ljava/lang/String;",
            f"const {registers[0]}, 0x0",
            f"aget-object {registers[0]}, {registers[1]}, {registers[0]}",
            f"return-object {registers[0]}",
            ":other_resource",
        ])

    def patch_ColorFade(smali_file):
        smali_class = smali_file.smali_class
        smali_class.add_field(".field private static final SHADER_LIST:[Ljava/lang/String;")
        if not smali_class.has_method(method = MethodDetails(name="<clinit>")):
            smali_class.items.append((
                'method',
                SmaliMethod(
                    '.method static constructor <clinit>()V',
                    smali_class,
                    ['.locals 3', 'return-void'],
                )
            ))
        smali_class.for_method(
            method = MethodDetails(name = "<clinit>", return_type = "V"),
            action = patch_ColorFadeInit,
        )
        smali_class.for_method(
            method = MethodDetails(name = "readFile", return_type = "Ljava/lang/String;"),
            action = patch_readFile,
        )

    def patch_GetBrightness(instruction):
        value = "0x0" if "Adjustment" in instruction.method else "0x3f800000"
        instruction = instruction.next_known()
        if instruction.instruction_type != InstructionType.MOVE_RESULT:
            return
        register = instruction.next.get_n_free_registers(1)[0]
        instruction.expand_after([
            f"const {register}, {value}",
            f"sub-float {instruction.registers[0]}, {register}, {instruction.registers[0]}",
        ])

    def patch_SetBrightness(instruction):
        registers = instruction.get_n_free_registers(2)
        value = "0x0" if "Adjustment" in instruction.method else "0x3f800000"
        instruction.expand_before([
            f"const {registers[0]}, {value}",
            f"sub-float {registers[1]}, {registers[0]}, {instruction.registers[-1]}",
        ])
        instruction.registers[-1] = registers[1]

    def patch_GetSetBrightness(instruction):
        registers = instruction.get_n_free_registers(2)
        value = "0x0" if "Adjustment" in instruction.method else "0x3f800000"
        instruction.expand_before([
            f"const {registers[0]}, {value}",
            f"sub-float {registers[1]}, {registers[0]}, {instruction.registers[-1]}",
        ])
        instruction.registers[-1] = registers[1]
        instruction = instruction.next_known()
        if instruction.instruction_type != InstructionType.MOVE_RESULT or 'djustment' in instruction.parent.name:
            return
        register = instruction.next.get_n_free_registers(1)[0]
        instruction.expand_after([
            f"const {register}, 0x3f800000",
            f"sub-float {instruction.registers[0]}, {register}, {instruction.registers[0]}",
        ])

    def patch_AddFadeOffInterpolator(instruction):
        registers = instruction.get_n_free_registers(2)
        instruction.expand_after([
            f"new-instance {registers[0]}, Landroid/view/animation/DecelerateInterpolator;",
            f"const {registers[1]}, 0x40800000",
            f"invoke-direct {{{registers[0]}, {registers[1]}}}, Landroid/view/animation/DecelerateInterpolator;-><init>(F)V",
            f"invoke-virtual {{{instruction.registers[0]}, {registers[0]}}}, Landroid/animation/ObjectAnimator;->setInterpolator(Landroid/animation/TimeInterpolator;)V",
        ])

    def wake_up_from_power_key(phone_window_manager):
        class_name = phone_window_manager.class_name
        if phone_window_manager.has_method(MethodDetails(name = "wakeUpFromPowerKey", parameters = "J")):
            return [f'invoke-direct {{p0, v1, v2}}, {class_name}->wakeUpFromPowerKey(J)V']
        wake_up_policy = 'Lcom/android/server/policy/WindowWakeUpPolicy;'
        return [
            f'iget-object v3, p0, {class_name}->mWindowWakeUpPolicy:{wake_up_policy}',
            f'const/4 v4, {hex(WAKE_REASON_POWER_BUTTON)}',
            'const-string v5, "android.policy:POWER"',
            f'invoke-virtual {{v3, v1, v2, v4, v5}}, {wake_up_policy}->wakeUp(JILjava/lang/String;)V',
        ]

    input_manager = (
        'Landroid/hardware/input/InputManagerGlobal;'
        if read_system_sdk("d/system/build.prop") >= ANDROID_14_SDK
        else 'Landroid/hardware/input/InputManager;'
    )

    def inject_input_event(event_register):
        return [
            f'invoke-static {{}}, {input_manager}->getInstance(){input_manager}',
            'move-result-object v0',
            'const/4 v2, 0x0',
            f'invoke-virtual {{v0, {event_register}, v2}}, {input_manager}->injectInputEvent(Landroid/view/InputEvent;I)Z',
        ]

    def patch_interceptKeyBeforeQueueing(method):
        first_instruction = method.first_instruction
        first_instruction.expand_after([
            'move-object/from16 v0, p0',
            'move-object/from16 v1, p1',
            f'invoke-direct {{v0, v1}}, {method.parent.class_name}->handleWakeUpOnVolume(Landroid/view/KeyEvent;)Z',
            'move-result v0',
            'if-eqz v0, :dont_skip',
            'const v0, 0x0',
            'return v0',
            ':dont_skip',
        ])
        method.parent.items.append((
                    'method',
                    SmaliMethod(
                        '.method private handleWakeUpOnVolume(Landroid/view/KeyEvent;)Z',
                        method.parent,
                        initial_instructions = [
                            '.locals 4',

                            'const-string v0, "sys.wakeup_on_volume"',
                            'invoke-static {v0}, Landroid/os/SystemProperties;->get(Ljava/lang/String;)Ljava/lang/String;',
                            'move-result-object v0',
                            'const-string v1, "1"',
                            'invoke-virtual {v1, v0}, Ljava/lang/String;->equals(Ljava/lang/Object;)Z',
                            'move-result v0',
                            'if-eqz v0, :return_no_action',

                            'invoke-virtual {p1}, Landroid/view/KeyEvent;->getKeyCode()I',
                            'move-result v0',
                            'const v1, 0x1a', # POWER
                            'if-eq v0, v1, :on_power_event',
                            'const v1, 0x18', # VOLUME UP
                            'if-eq v0, v1, :is_volume_event',
                            'const v1, 0x19', # VOLUME DOWN
                            'if-ne v0, v1, :return_no_action',

                            ':is_volume_event',
                            'invoke-virtual {p1}, Landroid/view/KeyEvent;->getAction()I',
                            'move-result v0',
                            'if-eqz v0, :on_key_down',
                            'const v1, 0x1',
                            'if-ne v0, v1, :return_no_action',
                            f'invoke-direct {{p0, p1}}, {method.parent.class_name}->handleVolumeKeyEventUp(Landroid/view/KeyEvent;)Z',
                            'move-result v0',
                            'return v0',

                            ':on_key_down',
                            f'invoke-direct {{p0, p1}}, {method.parent.class_name}->handleVolumeKeyEventDown(Landroid/view/KeyEvent;)Z',
                            'move-result v0',
                            'return v0',

                            ':on_power_event',
                            'const-string v2, "sys.linevibrator_touch"',
                            'invoke-static {v2}, Landroid/os/SystemProperties;->get(Ljava/lang/String;)Ljava/lang/String;',
                            'move-result-object v0',
                            ':try_number_type_start',
                            'invoke-static {v0}, Ljava/lang/Integer;->parseInt(Ljava/lang/String;)I',
                            'move-result v0',
                            ':try_number_type_end',
                            '.catchall {:try_number_type_start .. :try_number_type_end} :skip_flipping',
                            'if-gez v0, :skip_flipping',
                            'const v1, 0x0',
                            'sub-int v0, v1, v0',
                            'new-instance v1, Ljava/lang/StringBuilder;',
                            'invoke-direct {v1}, Ljava/lang/StringBuilder;-><init>()V',
                            'invoke-virtual {v1, v0}, Ljava/lang/StringBuilder;->append(I)Ljava/lang/StringBuilder;',
                            'invoke-virtual {v1}, Ljava/lang/StringBuilder;->toString()Ljava/lang/String;',
                            'move-result-object v1',
                            'invoke-static {v2, v1}, Landroid/os/SystemProperties;->set(Ljava/lang/String;Ljava/lang/String;)V',
                            ':skip_flipping',

                            ':return_no_action',
                            'const/4 v0, 0x0',
                            'return v0',
                        ]
                    )
                ))

        method.parent.items.append((
            'method',
            SmaliMethod(
                '.method private handleVolumeKeyEventUp(Landroid/view/KeyEvent;)Z',
                method.parent,
                initial_instructions = [
                    '.locals 4',

                    # RELEASE WAKELOCK
                    f'iget-object v0, p0, {method.parent.class_name}->mVolumeWakeLock:Landroid/os/PowerManager$WakeLock;',
                    'invoke-virtual {v0}, Landroid/os/PowerManager$WakeLock;->isHeld()Z',
                    'move-result v1',
                    'if-eqz v1, :delay_up_key',
                    'invoke-virtual {v0}, Landroid/os/PowerManager$WakeLock;->release()V',

                    # POST MESSAGES TO TURN SCREEN OFF
                    f'iget-object v0, p0, {method.parent.class_name}->mHandler:Landroid/os/Handler;',

                    f'const v1, {hex(595)}',
                    'invoke-virtual {v0, v1}, Landroid/os/Handler;->removeMessages(I)V',

                    f'const v1, {hex(596)}',
                    'invoke-virtual {v0, v1}, Landroid/os/Handler;->removeMessages(I)V',

                    f'const v1, {hex(595)}',
                    f'const-wide v2, {hex(500)}',
                    'invoke-virtual {v0, v1, v2, v3}, Landroid/os/Handler;->sendEmptyMessageDelayed(IJ)Z',

                    f'const v1, {hex(596)}',
                    f'const-wide v2, {hex(2650)}',
                    'invoke-virtual {v0, v1, v2, v3}, Landroid/os/Handler;->sendEmptyMessageDelayed(IJ)Z',

                    # RETURN
                    'const/4 v0, 0x0',
                    'return v0',

                    ':delay_up_key',
                    # COPY KEYEVENT
                    'new-instance v0, Landroid/view/KeyEvent;',
                    'invoke-direct {v0, p1}, Landroid/view/KeyEvent;-><init>(Landroid/view/KeyEvent;)V',
                    f'iput-object v0, p0, {method.parent.class_name}->mLastUpKeyEvent:Landroid/view/KeyEvent;',

                    # DELAY SENDING UP EVENT
                    f'iget-object v0, p0, {method.parent.class_name}->mHandler:Landroid/os/Handler;',
                    f'const v1, {hex(601)}',
                    f'const-wide v2, {hex(250)}',
                    'invoke-virtual {v0, v1, v2, v3}, Landroid/os/Handler;->sendEmptyMessageDelayed(IJ)Z',

                    'const/4 v0, 0x1',
                    'return v0',
                ]
            )
        ))

        method.parent.items.append((
                    'method',
                    SmaliMethod(
                        '.method private handleVolumeKeyEventDown(Landroid/view/KeyEvent;)Z',
                        method.parent,
                        initial_instructions = [
                            '.locals 6',
                            # SKIP KEYGUARD CHANGES IF INTERACTIVE
                            f'iget-object v0, p0, {method.parent.class_name}->mPowerManager:Landroid/os/PowerManager;',
                            'invoke-virtual {v0}, Landroid/os/PowerManager;->isInteractive()Z',
                            'move-result v1',
                            'if-nez v1, :return_no_down_action',

                            # DISABLE BACKLIGHT
                            'const-string v2, "sys.linevibrator_touch"',
                            'invoke-static {v2}, Landroid/os/SystemProperties;->get(Ljava/lang/String;)Ljava/lang/String;',
                            'move-result-object v0',
                            ':try_number_type_start',
                            'invoke-static {v0}, Ljava/lang/Integer;->parseInt(Ljava/lang/String;)I',
                            'move-result v0',
                            ':try_number_type_end',
                            '.catchall {:try_number_type_start .. :try_number_type_end} :skip_flipping',
                            'if-lez v0, :skip_flipping',
                            'const v1, 0x0',
                            'sub-int v0, v1, v0',
                            'new-instance v1, Ljava/lang/StringBuilder;',
                            'invoke-direct {v1}, Ljava/lang/StringBuilder;-><init>()V',
                            'invoke-virtual {v1, v0}, Ljava/lang/StringBuilder;->append(I)Ljava/lang/StringBuilder;',
                            'invoke-virtual {v1}, Ljava/lang/StringBuilder;->toString()Ljava/lang/String;',
                            'move-result-object v1',
                            'invoke-static {v2, v1}, Landroid/os/SystemProperties;->set(Ljava/lang/String;Ljava/lang/String;)V',
                            ':skip_flipping',

                            # MAKE KEYGUARD GO AWAY
                            f'invoke-virtual {{p0}}, {method.parent.class_name}->forceHideKeyguard()V',

                            # SKIP REST IF WAKELOCK IS HELD
                            f'iget-object v0, p0, {method.parent.class_name}->mVolumeWakeLock:Landroid/os/PowerManager$WakeLock;',
                            'invoke-virtual {v0}, Landroid/os/PowerManager$WakeLock;->isHeld()Z',
                            'move-result v1',
                            'if-nez v1, :return_no_down_action',

                            # WAKE UP AND ACQUIRE WAKELOCK
                            'invoke-static {}, Landroid/os/SystemClock;->uptimeMillis()J',
                            'move-result-wide v1',
                        ] + wake_up_from_power_key(method.parent) + [
                            f'const-wide v1, {hex(2300)}',
                            'invoke-virtual {v0, v1, v2}, Landroid/os/PowerManager$WakeLock;->acquire(J)V',

                            # COPY KEYEVENT
                            'new-instance v0, Landroid/view/KeyEvent;',
                            'invoke-direct {v0, p1}, Landroid/view/KeyEvent;-><init>(Landroid/view/KeyEvent;)V',
                            f'iput-object v0, p0, {method.parent.class_name}->mLastDownKeyEvent:Landroid/view/KeyEvent;',

                            # DELAY SENDING THE DOWN EVENT
                            f'iget-object v0, p0, {method.parent.class_name}->mHandler:Landroid/os/Handler;',
                            f'const v1, {hex(600)}',
                            f'const-wide v2, {hex(250)}',
                            'invoke-virtual {v0, v1, v2, v3}, Landroid/os/Handler;->sendEmptyMessageDelayed(IJ)Z',
                            'const/4 v0, 0x1',
                            'return v0',

                            ':return_no_down_action',
                            'const/4 v0, 0x0',
                            'return v0',
                        ]
                    )
                ))

        method.parent.items.append((
            'method',
            SmaliMethod(
                '.method public forceHideKeyguard()V',
                method.parent,
                initial_instructions = [
                    '.locals 3',
                    f'iget-object v0, p0, {method.parent.class_name}->mKeyguardDelegate:Lcom/android/server/policy/keyguard/KeyguardServiceDelegate;',
                    'if-eqz v0, :no_delegate',
                    'invoke-static {}, Landroid/os/SystemClock;->uptimeMillis()J',
                    'move-result-wide v1',
                    'invoke-virtual {v0, v1, v2}, Lcom/android/server/policy/keyguard/KeyguardServiceDelegate;->startKeyguardExitAnimation(J)V'
                    ':no_delegate',
                    'return-void',
                ]
            )
        ))

        method.parent.items.append((
            'method',
            SmaliMethod(
                '.method public sendPastKeyUpEvent()V',
                method.parent,
                initial_instructions = [
                    '.locals 3',
                    f'iget-object v1, p0, {method.parent.class_name}->mLastUpKeyEvent:Landroid/view/KeyEvent;',
                    'if-eqz v1, :no_up_event',
                ] + inject_input_event('v1') + [
                    'const v0, 0x0',
                    f'iput-object v0, p0, {method.parent.class_name}->mLastUpKeyEvent:Landroid/view/KeyEvent;',
                    ':no_up_event',
                    'return-void',
                ]
            )
        ))

        method.parent.items.append((
            'method',
            SmaliMethod(
                '.method public sendPastKeyDownEvent()V',
                method.parent,
                initial_instructions = [
                    '.locals 3',
                    f'iget-object v1, p0, {method.parent.class_name}->mLastDownKeyEvent:Landroid/view/KeyEvent;',
                    'if-eqz v1, :no_down_event',
                ] + inject_input_event('v1') + [
                    'const v0, 0x0',
                    f'iput-object v0, p0, {method.parent.class_name}->mLastDownKeyEvent:Landroid/view/KeyEvent;',
                    ':no_down_event',
                    'return-void',
                ]
            )
        ))

        method.parent.items.append((
            'method',
            SmaliMethod(
                '.method public flipMaxBrightness(I)V',
                method.parent,
                initial_instructions = [
                    '.locals 3',
                    'const-string v2, "sys.linevibrator_touch"',
                    'invoke-static {v2}, Landroid/os/SystemProperties;->get(Ljava/lang/String;)Ljava/lang/String;',
                    'move-result-object v0',
                    ':try_number_type_start',
                    'invoke-static {v0}, Ljava/lang/Integer;->parseInt(Ljava/lang/String;)I',
                    'move-result v0',
                    ':try_number_type_end',
                    '.catchall {:try_number_type_start .. :try_number_type_end} :skip_flipping',
                    'xor-int v0, v0, p1',
                    'if-ltz v0, :skip_flipping',
                    'const v1, 0x0',
                    'sub-int v0, v1, v0',
                    'new-instance v1, Ljava/lang/StringBuilder;',
                    'invoke-direct {v1}, Ljava/lang/StringBuilder;-><init>()V',
                    'invoke-virtual {v1, v0}, Ljava/lang/StringBuilder;->append(I)Ljava/lang/StringBuilder;',
                    'invoke-virtual {v1}, Ljava/lang/StringBuilder;->toString()Ljava/lang/String;',
                    'move-result-object v1',
                    'invoke-static {v2, v1}, Landroid/os/SystemProperties;->set(Ljava/lang/String;Ljava/lang/String;)V',
                    ':skip_flipping',
                    'return-void',
                ]
            )
        ))

    def patch_phoneWindowManagerInit(instruction):
        registers = instruction.next.get_n_free_registers(2)
        instruction.expand_after([
            f'const {registers[0]}, 0x10000006',
            f'const-string {registers[1]}, "Sys::VolumeWakeLock"',
            f'invoke-virtual {{{instruction.registers[0]}, {registers[0]}, {registers[1]}}}, Landroid/os/PowerManager;->newWakeLock(ILjava/lang/String;)Landroid/os/PowerManager$WakeLock;',
            f'move-result-object {registers[0]}',
            f'iput-object {registers[0]}, {instruction.registers[1]}, {instruction.parent.parent.class_name}->mVolumeWakeLock:Landroid/os/PowerManager$WakeLock;',
            f'const {registers[0]}, 0x0',
            f'iput-object {registers[0]}, {instruction.registers[1]}, {instruction.parent.parent.class_name}->mLastDownKeyEvent:Landroid/view/KeyEvent;',
            f'iput-object {registers[0]}, {instruction.registers[1]}, {instruction.parent.parent.class_name}->mLastUpKeyEvent:Landroid/view/KeyEvent;',
        ])

    def patch_windowManagerHandler(method):
        method.first_instruction.get_n_free_registers(4)
        method.first_instruction.expand_after([
            'iget v0, p1, Landroid/os/Message;->what:I',
            f'const v1, {hex(595)}',
            'if-eq v0, v1, :handle_go_to_sleep',
            f'const v1, {hex(596)}',
            'if-eq v0, v1, :handle_fix_backlight',
            f'const v1, {hex(600)}',
            'if-eq v0, v1, :handle_down',
            f'const v1, {hex(601)}',
            'if-eq v0, v1, :handle_up',
            'goto :handle_other_messages',

            ':handle_down',
            f'iget-object v0, p0, {method.parent.class_name}->this$0:{method.parent.class_name.split("$")[0]};',
            f'invoke-virtual {{v0}}, {method.parent.class_name.split("$")[0]};->sendPastKeyDownEvent()V',
            'return-void',

            ':handle_up',
            f'iget-object v0, p0, {method.parent.class_name}->this$0:{method.parent.class_name.split("$")[0]};',
            f'invoke-virtual {{v0}}, {method.parent.class_name.split("$")[0]};->sendPastKeyUpEvent()V',
            'return-void',

            ':handle_fix_backlight',
            'const-string v2, "sys.linevibrator_touch"',
            'invoke-static {v2}, Landroid/os/SystemProperties;->get(Ljava/lang/String;)Ljava/lang/String;',
            'move-result-object v0',
            ':try_number_type_start',
            'invoke-static {v0}, Ljava/lang/Integer;->parseInt(Ljava/lang/String;)I',
            'move-result v0',
            ':try_number_type_end',
            '.catchall {:try_number_type_start .. :try_number_type_end} :skip_flipping',
            'if-gez v0, :skip_flipping',
            'const v1, 0x0',
            'sub-int v0, v1, v0',
            'new-instance v1, Ljava/lang/StringBuilder;',
            'invoke-direct {v1}, Ljava/lang/StringBuilder;-><init>()V',
            'invoke-virtual {v1, v0}, Ljava/lang/StringBuilder;->append(I)Ljava/lang/StringBuilder;',
            'invoke-virtual {v1}, Ljava/lang/StringBuilder;->toString()Ljava/lang/String;',
            'move-result-object v1',
            'invoke-static {v2, v1}, Landroid/os/SystemProperties;->set(Ljava/lang/String;Ljava/lang/String;)V',
            ':skip_flipping',
            'return-void',

            ':handle_go_to_sleep',
            f'iget-object v0, p0, {method.parent.class_name}->this$0:{method.parent.class_name.split("$")[0]};',
            f'iget-object v1, v0, {method.parent.class_name.split("$")[0]};->mPowerManager:Landroid/os/PowerManager;',
            'invoke-static {}, Landroid/os/SystemClock;->uptimeMillis()J',
            'move-result-wide v2',
            'invoke-virtual {v1, v2, v3}, Landroid/os/PowerManager;->goToSleep(J)V',
            f'invoke-virtual {{v0}}, {method.parent.class_name.split("$")[0]};->forceHideKeyguard()V',
            'return-void',

            ':handle_other_messages',
        ])

    JarPatcher(
        "d/system/framework/services.jar",
        [
            *([
            FilePatch(
                file_patterns = [r"PhoneWindowManager\.smali"],
                patches = [
                    InstructionPatch(
                        method = "interceptKeyBeforeQueueing",
                        instruction = InstructionDetails(
                            instruction_type = InstructionType.FIELD_READ,
                            field_name = Matcher.regex(r'm?[Hh]andle[Vv]olume[Kk]eys[Ii]n[Ww][Mm]'),
                            data_type = "Z",
                        ),
                        action = lambda inst: inst.replace(f"const {inst.registers[0]}, 0x1")
                    ),
                    InstructionPatch(
                        method = MethodDetails(
                            name = Matcher.regex('<?init>?')
                        ),
                        instruction = InstructionDetails(
                            instruction_type = InstructionType.FIELD_WRITE,
                            field_name = Matcher.regex(r'm?[Pp]ower[Mm]anager$'),
                            data_type = "Landroid/os/PowerManager;",
                        ),
                        action = patch_phoneWindowManagerInit
                    ),
                    InstructionPatch(
                        method = "interceptKeyBeforeQueueing",
                        action = patch_interceptKeyBeforeQueueing
                    ),
                    InstructionPatch(
                        action = lambda file: file.smali_class.add_field(".field private mVolumeWakeLock:Landroid/os/PowerManager$WakeLock;")
                    ),
                    InstructionPatch(
                        action = lambda file: file.smali_class.add_field(".field private mLastUpKeyEvent:Landroid/view/KeyEvent;")
                    ),
                    InstructionPatch(
                        action = lambda file: file.smali_class.add_field(".field private mLastDownKeyEvent:Landroid/view/KeyEvent;")
                    ),
                ],
            ),
            FilePatch(
                file_patterns = [r"PhoneWindowManager[a-zA-Z0-9\$]+Handler\.smali"],
                patches = [
                    InstructionPatch(
                        method = "handleMessage",
                        action = patch_windowManagerHandler
                    ),
                ],
            ),
            ] if PATCH_VOLUME_WAKE else []),
            FilePatch(
                file_patterns = [r"BatterySaverPolicy.*\.smali"],
                patches = [
                    InstructionPatch(
                        instruction = InstructionDetails(
                            instruction_type = InstructionType.FIELD_READ,
                            field_name = Matcher.regex(r'm?([Ee]nableNightMode|[Dd]isable[Aa][Oo][Dd])'),
                            data_type = "Z",
                        ),
                        action = lambda inst: inst.replace(f"const {inst.registers[0]}, 0x0")
                    ),
                    InstructionPatch(
                        instruction = InstructionDetails(
                            instruction_type = InstructionType.FIELD_WRITE,
                            field_name = Matcher.regex(r'm?([Ee]nableNightMode|[Dd]isable[Aa][Oo][Dd])'),
                            data_type = "Z",
                        ),
                        action = lambda inst: inst.insert_before(f"const {inst.registers[0]}, 0x0")
                    ),
                ]
            ),
            FilePatch(
                file_patterns = [r"DisplayPowerController[0-9]*\.smali"],
                patches = [
                    InstructionPatch(
                        method = "updatePowerStateInternal",
                        instruction = InstructionDetails(
                            instruction_type = InstructionType.METHOD_INVOKE,
                            method = "onBrightnessChanged",
                        ),
                        action = lambda inst: inst.expand_after([
                            f"move-object/from16 {inst.registers[0]}, p0",
                            f"iput {inst.registers[1]}, {inst.registers[0]}, {inst.parent.parent.class_name}->mChangedBrightnessValue:F"
                        ])
                    ),
                    InstructionPatch(
                        instruction = InstructionDetails(
                            instruction_type = InstructionType.FIELD_WRITE,
                            field_name = "mColorFadeOffAnimator",
                        ),
                        action = patch_AddFadeOffInterpolator
                    ),
                    InstructionPatch(
                        method = MethodDetails(
                            access_modifiers = Matcher.contains('constructor'),
                        ),
                        instruction = InstructionDetails(
                            instruction_type = InstructionType.FIELD_WRITE,
                            field_name = "mLeadDisplayId",
                        ),
                        action = lambda inst: inst.expand_after([
                            f"const/4 {inst.registers[0]}, 0x0",
                            f"iput {inst.registers[0]}, {inst.registers[1]}, {inst.parent.parent.class_name}->mChangedBrightnessValue:F"
                        ])
                    ),
                    InstructionPatch(
                        action = lambda file: file.smali_class.add_field(".field private mChangedBrightnessValue:F")
                    ),
                    InstructionPatch(
                        method = "updatePowerState",
                        instruction = InstructionDetails(
                            instruction_type = InstructionType.METHOD_INVOKE,
                            method = "updatePowerStateInternal",
                        ),
                        action = patch_updatePowerStateInternal,
                    ),
                    *([InstructionPatch(
                        instruction = InstructionDetails(
                            instruction_type = InstructionType.METHOD_INVOKE,
                            return_type = "V",
                            method = "end",
                            class_name = Matcher.regex(r".*ObjectAnimator;?"),
                        ),
                        action = lambda inst: inst.prev_known().field_name == 'mColorFadeOffAnimator' and setattr(inst, 'method', 'start')
                    )] if PATCH_COLOR_FADE_OFF_ANIMATOR else []),
                    InstructionPatch(
                        instruction = InstructionDetails(
                            instruction_type = InstructionType.METHOD_INVOKE,
                            return_type = "V",
                            method = "start",
                            class_name = Matcher.regex(r".*android/animation/(Object|Value)Animator;?"),
                        ),
                        action = patch_OverrideAnimatorScale
                    ),
                ]
            ),
            FilePatch(
                file_patterns = [r".*[Ww]allpaper.*\.smali"],
                patches = [
                    InstructionPatch(
                        instruction = InstructionDetails(
                            instruction_type = InstructionType.METHOD_INVOKE,
                            return_type = "V",
                            method = "start",
                            class_name = Matcher.regex(r".*android/animation/(Object|Value)Animator;?"),
                        ),
                        action = patch_OverrideAnimatorScale
                    ),
                ],
            ),
            FilePatch(
                file_patterns = [r"ColorDisplayService\$.*[Nn]ight[Dd]isplay.*\.smali"],
                patches = [
                    InstructionPatch(
                        method = "onColorTemperatureChanged",
                        action = patch_onColorTemperatureChanged,
                    )
                ]
            ),
            FilePatch(
                file_patterns = [r"ColorDisplayService\$.*[Ii]nternal.*\.smali"],
                patches = [
                    InstructionPatch(action = patch_ColorDisplayServiceInternal),
                ]
            ),
            FilePatch(
                file_patterns = [r"Vibrator(Manager)?Service\.smali"],
                patches = [
                    InstructionPatch(
                        instruction = InstructionDetails(
                            instruction_type = InstructionType.METHOD_INVOKE,
                            method = "startVibrationLocked",
                        ),
                        action = extract_invokeVibrationLocked,
                    ),
                    InstructionPatch(
                        method = "startVibrationLocked",
                        action = patch_startVibrationLocked,
                    ),
                    InstructionPatch(
                        method = "tempStartVibrationLocked",
                        action = lambda method: setattr(method, 'name', 'startVibrationLocked'),
                    ),
                ]
            ),
            FilePatch(
                file_patterns = [r"VibrationScaler\.smali"],
                patches = [
                    InstructionPatch(
                        field = FieldDetails(
                            name = Matcher.regex(r"SCALE_FACTOR_[A-Z_]+"),
                            type = "F",
                            value = Matcher.regex(r"\d+\.\d+f"),
                        ),
                        action = lambda field: setattr(field, 'value', f'{float(str(field.value)[:-1])**2.0+VIBRATION_SCALE_BOOST:.1f}f')
                    ),
                    InstructionPatch(
                        method = "scaleLevelToScaleFactor",
                        action = patch_scaleLevelToScaleFactor,
                    ),
                    InstructionPatch(
                        method = "tempScaleLevelToScaleFactor",
                        action = lambda method: setattr(method, 'name', 'scaleLevelToScaleFactor'),
                    ),
                ]
            ),
            FilePatch(
                file_patterns = [r"ColorFade\.smali"],
                patches = [
                    InstructionPatch(
                        action = patch_ColorFade
                    ),
                ]
            ),
            FilePatch(
                file_patterns = [r"BurnInProtection.*\.smali"],
                patches = [
                    InstructionPatch(
                        method = MethodDetails(
                            name = "updateBurnInProtection",
                            return_type = "V",
                        ),
                        action = lambda method: method.replace_with_lines([
                            'return-void'
                        ])
                    )
                ]
            ),
            FilePatch(
                file_patterns = [r"AutomaticBrightnessController\S*\.smali"],
                patches = [
                    InstructionPatch(
                        instruction = InstructionDetails(
                            InstructionType.METHOD_INVOKE,
                            method = Matcher.regex(r"(getBrightness|convertToFloatScale)"),
                            return_type = "F",
                            class_name = Matcher.regex(r".*BrightnessMappingStrategy.*"),
                        ),
                        action = patch_GetBrightness
                    ),
                    InstructionPatch(
                        instruction = InstructionDetails(
                            InstructionType.METHOD_INVOKE,
                            method = Matcher.regex(r"(convertTo.*Nits|addUserDataPoint)"),
                            class_name = Matcher.regex(r".*BrightnessMappingStrategy.*"),
                            param_types = Matcher.regex(r".*F"),
                        ),
                        action = patch_SetBrightness
                    ),
                    InstructionPatch(
                        # setAmbientLux asks HysteresisLevels for thresholds in lux, which must not be
                        # mirrored like a 0..1 brightness: 1 - (1 - lux) pinned the darkening threshold
                        # at 1 lux, so after bright light the frontlight stayed off until the screen
                        # was turned off and on.
                        method = MethodDetails(name = Matcher.regex(r"(?!setAmbientLux$)")),
                        instruction = InstructionDetails(
                            InstructionType.METHOD_INVOKE,
                            method = Matcher.regex(r"get.*Threshold.*"),
                            class_name = Matcher.regex(r".*HysteresisLevels.*"),
                            param_types = Matcher.regex(r".*F"),
                        ),
                        action = patch_GetSetBrightness
                    ),
                ],
            )
        ],
        "../magisk_module/system/framework/services.jar"
    ).patch(api = 29)

def patch_systemui():
    values_per_scrim_enum = {
        "AOD": {
            "mFrontAlpha": "0x0",
            "mFrontTint": "0x0",
        },
        "KEYGUARD": {
            "mBehindAlpha": "0x0",
            "mBehindTint": "0x0",
            "mNotifAlpha": "0X0",
        },
    }
    scrim_enum_triples = list((key1, key2, value) for key1, nested_dict in values_per_scrim_enum.items() for key2, value in nested_dict.items())

    def force_scrim_value(smali_class, key, value):
        smali_class.for_instruction(
            InstructionDetails(
              instruction_type = InstructionType.FIELD_WRITE,
              field_name = key,
            ),
            lambda nested_insr: nested_insr.insert_before(f"const{nested_insr.modifier} {nested_insr.registers[0]}, {value}")
        )

    def find_smali_file(file_name):
        for root, _, files in os.walk("."):
            if file_name in files:
                return os.path.join(root, file_name)
        return None

    def patch_ScrimStatesNamedByBaseConstructor():
        base_path = find_smali_file("ScrimState.smali")
        if base_path is None:
            return
        with open(base_path, "r") as file:
            base_smali = file.read()
        named_subclasses = re.findall(
            r'new-instance (v\d+), L[\w/]+/(ScrimState\$\d+);'
            r'(?:(?!new-instance).)*?const-string v\d+, "(\w+)"'
            r'(?:(?!new-instance).)*?invoke-direct \{\1, [^}]*\}, L[\w/]+/ScrimState;-><init>\(Ljava/lang/String;I\)V',
            base_smali,
            re.DOTALL,
        )
        for _, subclass, enum in named_subclasses:
            if enum not in values_per_scrim_enum:
                continue
            subclass_file = SmaliFile(os.path.join(os.path.dirname(base_path), f"{subclass}.smali"))
            for key, value in values_per_scrim_enum[enum].items():
                force_scrim_value(subclass_file.smali_class, key, value)
            subclass_file.save_file()

    wallpaper_flag_count = 0
    def patch_WallpaperFlags(instruction):
        nonlocal wallpaper_flag_count
        next_instruction = instruction.next_known()
        registers = next_instruction.next.get_n_free_registers(1)
        next_instruction.expand_after([
            f'iget-boolean {registers[0]}, {instruction.registers[0]}, {instruction.parent.parent.class_name}->mInAmbientMode:Z',
            f'if-eqz {registers[0]}, :ambient_cond_{wallpaper_flag_count}_normal',
            f'const {registers[0]}, 0x1',
            f'if-ne {registers[0]}, {next_instruction.registers[0]}, :ambient_cond_{wallpaper_flag_count}_normal',
            f'const {next_instruction.registers[0]}, 0x2',
            f':ambient_cond_{wallpaper_flag_count}_normal',
        ])
        wallpaper_flag_count+=1

    def patch_UnlockedScreenOffAnimationController(instruction):
        invoke_instruction = instruction.next_known()
        if invoke_instruction.instruction_type != InstructionType.METHOD_INVOKE or len(invoke_instruction.registers) == 0 or invoke_instruction.registers[-1] != instruction.registers[0]:
            return
        result_instruction = invoke_instruction.next_known()
        if result_instruction.instruction_type != InstructionType.MOVE_RESULT:
            return
        if "object" in result_instruction.modifier:
            result_instruction.insert_after(f"const-string {result_instruction.registers[0]}, \"1\"")
        else:
            result_instruction.insert_after(f"const {result_instruction.registers[0]}, 0x3f800000")

    def patch_ImageWallpaperInit(method):
        registers = method.first_instruction.next.get_n_free_registers(1)
        method.first_instruction.expand_after([
            f'const/4 {registers[0]}, 0x0',
            f'iput-boolean {registers[0]}, p0, {method.parent.class_name}->mInAmbientMode:Z',
        ])

    def patch_ImageWallpaperEngine(smali_file):
        smali_file.smali_class.add_field('.field private volatile mInAmbientMode:Z')
        smali_file.smali_class.items.append((
            'method',
            SmaliMethod(
                '.method public onAmbientModeChanged(ZJ)V',
                smali_file.smali_class,
                initial_instructions = [
                    '.locals 7',
                    f'iget-object v5, p0, {smali_file.smali_class.class_name}->mLock:Ljava/lang/Object;',
                    'monitor-enter v5',
                    f'iget-boolean p2, p0, {smali_file.smali_class.class_name}->mInAmbientMode:Z',
                    'if-eq p1, p2, :cond_no_update',
                    f'iput-boolean p1, p0, {smali_file.smali_class.class_name}->mInAmbientMode:Z',
                    f'iget-object v0, p0, {smali_file.smali_class.class_name}->mWallpaperManager:Landroid/app/WallpaperManager;',
                    f'iget-object v1, p0, {smali_file.smali_class.class_name}->this$0:{smali_file.smali_class.class_name.rsplit("$", 1)[0]};',
                    f'iget-object v1, v1, {smali_file.smali_class.class_name.rsplit("$", 1)[0]};->mUserTracker:Lcom/android/systemui/settings/UserTracker;',
                    'check-cast v1, Lcom/android/systemui/settings/UserTrackerImpl;',
                    'invoke-virtual {v1}, Lcom/android/systemui/settings/UserTrackerImpl;->getUserId()I',
                    'move-result v1',
                    'const v2, 0x0',
                    'const v4, 0x1',
                    f'invoke-virtual {{p0}}, {smali_file.smali_class.class_name}->getWallpaperFlags()I',
                    'move-result v3',
                    'const v6, 0x3',
                    'if-eq v6, v3, :cond_no_update',
                    'invoke-virtual {v0, v1, v2, v3, v4}, Landroid/app/WallpaperManager;->getBitmapAsUser(IZIZ)Landroid/graphics/Bitmap;',
                    'move-result-object v0',
                    'if-eqz v0, :cond_no_update',
                    f'invoke-virtual {{p0, v0}}, {smali_file.smali_class.class_name}->drawFrameOnCanvas(Landroid/graphics/Bitmap;)V',
                    ':cond_no_update',
                    'monitor-exit v5',
                    'return-void',
                ]
            )
        ))
        smali_file.smali_class.for_instruction(
            InstructionDetails(
                instruction_type = InstructionType.METHOD_INVOKE,
                method = "getWallpaperFlags",
            ),
            action = patch_WallpaperFlags,
        )
        smali_file.smali_class.for_method(
            MethodDetails(name = "<init>", return_type = "V"),
            action = patch_ImageWallpaperInit,
        )

    def patch_RemoveInvokeWithResult(instruction, result = "0x1"):
        next_instruction = instruction.next_known()
        instruction.remove()
        if next_instruction.instruction_type == InstructionType.MOVE_RESULT:
            next_instruction.replace(f'const {next_instruction.registers[0]}, {result}')

    JarPatcher(
        "d/system/system_ext/priv-app/SystemUI/SystemUI.apk",
        [
            # The stacked dual-SIM icon draws its empty signal bars in code at 30% alpha, which e-ink dithers
            # into grey speckles; they go transparent. The single-SIM icon uses the SettingsLib drawables
            # that a9-eink-statusbar-icons.apk replaces.
            FilePatch(
                file_patterns = [r"StackedMobileIconKt\.smali"],
                patches = [
                    InstructionPatch(
                        instruction = InstructionDetails(
                            instruction_type = InstructionType.CONSTANT,
                            constant_value = Matcher.regex(r"0x3e99999a\b"),
                        ),
                        action = lambda instruction: instruction.replace(f'const {instruction.registers[0]}, 0x0'),
                    ),
                ],
            ),
            FilePatch(
                file_patterns = [r"Doze(Sensors|Triggers).*\.smali"],
                patches = [
                    InstructionPatch(
                        instruction = InstructionDetails(
                            instruction_type = InstructionType.FIELD_WRITE,
                            field_name = Matcher.regex(r"mListening((TouchScreen|Prox)\S*Sensors?)?"),
                            data_type = "Z",
                        ),
                        action = lambda instruction: instruction.insert_before(f'const {instruction.registers[0]}, 0x0'),
                    ),
                    InstructionPatch(
                        instruction = InstructionDetails(
                            instruction_type = InstructionType.FIELD_READ,
                            field_name = Matcher.regex(r"mListening((TouchScreen|Prox)\S*Sensors?)?"),
                            data_type = "Z",
                        ),
                        action = lambda instruction: instruction.replace(f'const {instruction.registers[0]}, 0x0'),
                    ),
                    InstructionPatch(
                        instruction = InstructionDetails(
                            instruction_type = InstructionType.METHOD_INVOKE,
                            method = Matcher.regex(r"(register|resume)"),
                            class_name = Matcher.regex(r'.*(Proximity|Threshold)Sensor;?'),
                        ),
                        action = lambda instruction: instruction.remove()
                    ),
                    InstructionPatch(
                        instruction = InstructionDetails(
                            instruction_type = InstructionType.METHOD_INVOKE,
                            method = Matcher.regex(r"(add|remove)Callback"),
                            class_name = Matcher.regex(r'.*DevicePostureController;?'),
                        ),
                        action = lambda instruction: instruction.remove()
                    ),
                    InstructionPatch(
                        instruction = InstructionDetails(
                            instruction_type = InstructionType.METHOD_INVOKE,
                            method = Matcher.regex(r"(un)?register(Settings|Content)Observer(ForUser)?"),
                            class_name = Matcher.regex(r'.*(Settings|Sensor);?'),
                        ),
                        action = lambda instruction: instruction.remove()
                    ),
                    InstructionPatch(
                        instruction = InstructionDetails(
                            instruction_type = InstructionType.METHOD_INVOKE,
                            method = "requestTriggerSensor",
                            class_name = Matcher.regex(r'.*SensorManager;?'),
                        ),
                        action = patch_RemoveInvokeWithResult
                    ),
                ],
            ),
            FilePatch(
                file_patterns = [r"UnlockedScreenOffAnimationController.*\.smali"],
                patches = [
                    InstructionPatch(
                        instruction = InstructionDetails(
                            instruction_type = InstructionType.CONSTANT,
                            constant_value = Matcher.regex(rf'(?i)"?animator_duration_scale"?'),
                        ),
                        action = patch_UnlockedScreenOffAnimationController,
                    ),
                ],
            ),
            FilePatch(
                file_patterns = [r".*Clock.*\.smali"],
                patches = [
                    InstructionPatch(
                        instruction = InstructionDetails(
                            instruction_type = InstructionType.FIELD_READ,
                            field_name = Matcher.regex(r'm?[Dd]oz(e|ing)([wW]eight|[cC]olor)'),
                        ),
                        action = lambda inst: setattr(inst, 'field_name', re.sub(r'm?[Dd]oz(e|ing)', 'lockScreen', inst.field_name))
                    )
                ]
            ),
            FilePatch(
                file_patterns = [r".*[Kk]ey[Gg]uard.*\.smali"],
                patches = [
                    InstructionPatch(
                        instruction = InstructionDetails(
                            instruction_type = InstructionType.FIELD_WRITE,
                            field_name = Matcher.regex(r'[\w]*[Tt]ext[Cc]olor[\w]*'),
                            data_type = Matcher.regex(r'\S*/ColorStateList;'),
                        ),
                        action = lambda inst: inst.expand_before([
                            f"const {inst.registers[0]}, 0xff444444",
                            f"invoke-static {{{inst.registers[0]}}}, Landroid/content/res/ColorStateList;->valueOf(I)Landroid/content/res/ColorStateList;",
                            f"move-result-object {inst.registers[0]}",
                        ])
                    ),
                    InstructionPatch(
                        instruction = InstructionDetails(
                            instruction_type = InstructionType.FIELD_READ,
                            field_name = Matcher.regex(r'[a-zA-Z]*(D|d)arkAmount'),
                            data_type = "F",
                        ),
                        action = lambda inst: inst.replace(f"const {inst.registers[0]}, 0x0")
                    )
                ]
            ),
            FilePatch(
                file_patterns = [r".*Icon.*\.smali"],
                patches = [
                    InstructionPatch(
                        instruction = InstructionDetails(
                            instruction_type = InstructionType.FIELD_READ,
                            field_name = Matcher.regex(r'm?(D|d)ozeAmount'),
                            data_type = "F",
                        ),
                        action = lambda inst: inst.replace(f"const {inst.registers[0]}, 0x0")
                    )
                ]
            ),
            FilePatch(
                file_patterns = [r"Scrim.*\.smali", r"Keyguard.*\.smali"],
                patches = [
                    InstructionPatch(
                        instruction = InstructionDetails(
                            instruction_type = InstructionType.FIELD_READ,
                            field_name = Matcher.regex(r'[a-zA-Z]*(S|s)upportsAmbientMode'),
                            data_type = "Z",
                        ),
                        action = lambda inst: inst.replace(f"const/4 {inst.registers[0]}, 0x1")
                    )
                ]
            ),
            FilePatch(
                file_patterns = [r".*Notification.*Doze.*\.smali"],
                patches = [
                    InstructionPatch(
                        method = "updateGrayscale",
                        action = lambda method: method.replace_with_lines(["return-void"])
                    )
                ]
            ),
            FilePatch(
                file_patterns = [r".*ScrimState.*\.smali"],
                patches = list(
                    InstructionPatch(
                        method = "<init>",
                        instruction = InstructionDetails(
                          instruction_type = InstructionType.CONSTANT,
                          constant_value = Matcher.regex(rf'"?{enum}"?'),
                        ),
                        action = lambda inst, key=key, value=value: force_scrim_value(inst.parent.parent, key, value)
                    ) for (enum, key, value) in scrim_enum_triples
                )
            ),
            FunctionPatch(action = patch_ScrimStatesNamedByBaseConstructor),
            FilePatch(
                file_patterns = [
                    r".*[Ww]allpaper.*\.smali",
                    r".*[Kk]eyguard.*\.smali",
                    r".*[Ss]crim.*\.smali",
                    r".*([Ss]tatus|[Ll]ight)[Bb]ar.*\.smali",
                ],
                patches = [
                    InstructionPatch(
                        instruction = InstructionDetails(
                            instruction_type = InstructionType.METHOD_INVOKE,
                            return_type = "V",
                            method = "start",
                            class_name = Matcher.regex(r".*android/animation/(Object|Value)Animator;?"),
                        ),
                        action = patch_OverrideAnimatorScale
                    ),
                ],
            ),
            FilePatch(
                file_patterns = [r".*KeyguardViewMediator.*\.smali"],
                patches = [
                    InstructionPatch(
                        instruction = InstructionDetails(
                          instruction_type = InstructionType.CONSTANT,
                          constant_value = Matcher.regex(r'"?com.android.systemui:BOUNCER_DOZING"?'),
                        ),
                        action = lambda inst: inst.next_known().remove() if inst.next_known() is not None and inst.next_known().method == "wakeUp" else None
                    ),
                ]
            ),
            FilePatch(
                file_patterns = [r".*ImageWallpaper\$[a-zA-Z]*Engine\.smali"],
                patches = [
                    InstructionPatch(
                        action = patch_ImageWallpaperEngine
                    )
                ]
            ),
            FunctionPatch(action=patch_SystemUIRes),
        ],
        "../magisk_module/system/system_ext/priv-app/SystemUI/SystemUI.apk"
    ).patch(install = ["d/system/framework/framework-res.apk", "d/system/system_ext/priv-app/SystemUI/SystemUI.apk"],
            sign = True, use_res = True, api = 29)

def patch_SystemUIRes():
    with open('res/values/styles.xml', 'r') as f:
        content_xml = f.read()
        
    content_xml = content_xml.replace('<style name="Theme.SystemUI.MediaProjectionAppSelector" parent="@android:style/Theme.DeviceDefault.Chooser" />', '''<style name="Theme.SystemUI.MediaProjectionAppSelector" parent="@android:style/Theme.DeviceDefault.Chooser" >
    <item name="android:backgroundDimAmount">0</item>
    </style>
''')
    content_xml = content_xml.replace('<item name="android:backgroundDimAmount">0.32</item>', '<item name="android:backgroundDimAmount">0</item>')
    
    with open('res/values/styles.xml', 'w') as file:
        file.write(content_xml)

def patch_AddTintToCall():
    namespaces = {
        'android': 'http://schemas.android.com/apk/res/android',
        'app': 'http://schemas.android.com/apk/res-auto'
    }

    for prefix, uri in namespaces.items():
        ET.register_namespace(prefix, uri)

    with open('res/layout/swipe_up_down_method.xml', 'r') as f:
        content_xml = ET.fromstring(f.read())

    content_xml.set('{http://schemas.android.com/apk/res/android}background', '#66000000')

    for elem in content_xml.iter():
        margin_start = elem.get('{http://schemas.android.com/apk/res/android}layout_marginStart')
        margin_end = elem.get('{http://schemas.android.com/apk/res/android}layout_marginEnd')

        if margin_start:
            elem.set('{http://schemas.android.com/apk/res/android}paddingStart', margin_start)
            elem.attrib.pop('{http://schemas.android.com/apk/res/android}layout_marginStart', None)

        if margin_end:
            elem.set('{http://schemas.android.com/apk/res/android}paddingEnd', margin_end)
            elem.attrib.pop('{http://schemas.android.com/apk/res/android}layout_marginEnd', None)

    with open('res/layout/swipe_up_down_method.xml', 'w') as file:
        ET.ElementTree(content_xml).write(file, encoding="unicode", xml_declaration=True)


def patch_CallUI():
    JarPatcher(
        "d/system/product/priv-app/Dialer/Dialer.apk",
        [
            FunctionPatch(action=patch_AddTintToCall)
        ],
        "../magisk_module/system/product/priv-app/Dialer/Dialer.apk"
    # Without the image's own framework apktool decodes against its bundled one, whose resource
    # ids differ: styles then point at unrelated private strings and the rebuild fails.
    ).patch(install = ["d/system/framework/framework-res.apk"], sign = True, use_res = True,
            use_src = False, api = 29)

def patch_MessagingLightActionBar():
    # namespaces = {
    #     'android': 'http://schemas.android.com/apk/res/android',
    #     'app': 'http://schemas.android.com/apk/res-auto'
    # }

    # for prefix, uri in namespaces.items():
    #     ET.register_namespace(prefix, uri)

    with open('res/values/styles.xml', 'r') as f:
        content_xml = f.read()
        
    content_xml = content_xml.replace('<style name="LaunchTheme" parent="@style/Theme.AppCompat.DayNight.DarkActionBar">', '<style name="LaunchTheme" parent="@style/Theme.AppCompat.DayNight">')
    content_xml = content_xml.replace('<style name="Theme.AppCompat.Light.DarkActionBar" parent="@style/Base.Theme.AppCompat.Light.DarkActionBar" />', '<style name="Theme.AppCompat.Light.DarkActionBar" parent="@style/Base.Theme.AppCompat.Light.LightActionBar" />')
    content_xml = content_xml.replace('<item name="android:textColor">@color/action_bar_title_text_color</item>', '<item name="android:textColor">#000000</item>')
    content_xml = content_xml.replace('<style name="BugleBaseTheme" parent="@style/Theme.AppCompat.Light.DarkActionBar">', '''<style name="MyActionBarTitle" parent="@style/TextAppearance.AppCompat.Widget.ActionBar.Title">
        <item name="android:textColor">#000000</item>
    </style>
    <style name="Base.ThemeOverlay.AppCompat.Light.ActionBar" parent="@style/Base.ThemeOverlay.AppCompat.Light">
        <item name="colorControlNormal">?android:textColorPrimary</item>
        <item name="android:background">#FFFFFF</item>
        <item name="titleTextStyle">@style/MyActionBarTitle</item>
        <item name="searchViewStyle">@style/Widget.AppCompat.SearchView.ActionBar</item>
    </style>
    <style name="ThemeOverlay.AppCompat.Light.ActionBar" parent="@style/Base.ThemeOverlay.AppCompat.Light.ActionBar" />
<style name="Base.Theme.AppCompat.Light.LightActionBar" parent="@style/Base.Theme.AppCompat.Light">
        <item name="actionBarPopupTheme">@style/ThemeOverlay.AppCompat.Light</item>
        <item name="actionBarTheme">@style/ThemeOverlay.AppCompat.Light.ActionBar</item>
        <item name="actionBarWidgetTheme">@null</item>
        <item name="actionModeTheme">?actionBarTheme</item>
        <item name="colorPrimary">@color/primary_material_light</item>
        <item name="colorPrimaryDark">@color/primary_dark_material_light</item>
        <item name="listChoiceBackgroundIndicator">@drawable/abc_list_selector_holo_light</item>
    </style>
    <style name="Theme.AppCompat.Light.LightActionBar" parent="@style/Base.Theme.AppCompat.Light.LightActionBar" />
    <style name="BugleBaseTheme" parent="@style/Theme.AppCompat.Light.LightActionBar">''')

    with open('res/values/styles.xml', 'w') as file:
        file.write(content_xml)


    with open('res/drawable/message_bubble_incoming_no_arrow.xml', 'r') as f:
        drawable_xml = f.read()
    drawable_xml = drawable_xml.replace('<solid android:color="@color/color_filter_base_color" />', '<solid android:color="#ffffff" /><stroke android:width="1dp" android:color="#000000" />')
    with open('res/drawable/message_bubble_incoming_no_arrow.xml', 'w') as file:
        file.write(drawable_xml)

    with open('res/drawable/message_bubble_outgoing_no_arrow.xml', 'r') as f:
        drawable_xml = f.read()
    drawable_xml = drawable_xml.replace('<solid android:color="@color/color_filter_base_color" />', '<solid android:color="#ffffff" /><stroke android:width="1dp" android:color="#000000" />')
    with open('res/drawable/message_bubble_outgoing_no_arrow.xml', 'w') as file:
        file.write(drawable_xml)

def patch_Messaging():
    JarPatcher(
        "d/system/product/app/messaging/messaging.apk",
        [
            FunctionPatch(action=patch_MessagingLightActionBar)
        ],
        "../magisk_module/system/product/app/messaging/messaging.apk"
    ).patch(install = ["d/system/framework/framework-res.apk"], sign = True, use_res = True,
            use_src = False, api = 29)

def update_build_prop():
    properties = {
        # Phone information
        "ro.product.brand": "Crosscall",
        "ro.product.device": "HLTE556N",
        "ro.product.manufacturer": "QUALCOMM",
        "ro.product.model": "HLTE556N",
        "ro.product.name": "HLTE556N",
        "ro.sf.lcd_density": "360",
        # Fix root detection
        "ro.build.selinux": "1",
        "ro.build.tags": "release-keys",
        "ro.secure": "1",
        "ro.debuggable": "0",
        "ro.build.type": "user",
        # Disable blur
        "ro.launcher.blur.appLaunch": "0",
        "ro.surface_flinger.supports_background_blur": "0",
        "ro.sf.blurs_are_expensive": "1",
        "persist.sys.sf.disable_blurs": "1",
        # Disable animations
        "debug.sf.nobootanimation": "1",
        "persist.sys.rotation.animation": "0",
        "sys.disable_ext_animation": "1",
        "ro.vendor.line.vibrator": "true",
        # Recent apps
        "ro.recents.grid": "true",
        # The GSI leaves it unset, so a fresh install allows only 2G/3G. 9 is LTE/GSM/WCDMA, one per SIM slot.
        "ro.telephony.default_network": "9,9",
        # Carrier configs in the GSI mark VoLTE unavailable for carriers like Tele2 Russia, so calls fell back
        # to 3G, and nothing at all where 3G is shut down. The stock IMS service handles VoLTE; this makes it
        # available and shows the VoLTE switch in the SIM settings, which turns it off per user.
        "persist.dbg.volte_avail_ovr": "1",
        # Treble Settings audio toggles the A9 needs (Qualcomm and Misc pages), on from the first boot: with the
        # stock audio policy, VoIP apps switched to the earpiece play stereo into the mono path and sound fast and
        # high-pitched. The switches in Treble Settings still show off: the app keeps its own preferences.
        "persist.sys.phh.caf.audio_policy": "1",
        "persist.sys.phh.disable_stereo_voip": "true",
        "persist.sys.overlay.devinputjack": "true",
        # The stock audio HAL routes wired headphones through the ESS ES9218 Hi-Fi DAC only when this is set; on the
        # stock firmware the Hisense music player set it, and the GSI does not ship that player.
        "persist.vendor.hmct.hifi_on": "1",
    }
    logging.info("Updating build.prop...")
    with open("d/system/build.prop", "r") as file:
        lines = file.readlines()

    with open("d/system/build.prop", "w") as file:
        for line in lines:
            key = line.split("=")[0]
            if key in properties:
                file.write(f"{key}={properties[key]}\n")
            else:
                file.write(line)

        for key, value in properties.items():
            if key not in set([line.split("=")[0] for line in lines]):
                file.write(f"{key}={value}\n")

# Android 16 init rejects "$(" inside rc commands as deprecated property syntax,
# so the accessibility shell logic has to live in a script instead of `sh -c`.
ENABLE_ACCESSIBILITY_SCRIPT = "/system/bin/a9-enable-accessibility.sh"

def install_enable_accessibility_script():
    script_path = f"d{ENABLE_ACCESSIBILITY_SCRIPT}"
    with open(script_path, "w") as file:
        file.write(
            '#!/system/bin/sh\n'
            'new_service=com.lmqr.ha9_comp_service/.A9AccessibilityService\n'
            'existing=$(/system/bin/settings get secure enabled_accessibility_services)\n'
            'case "$existing" in\n'
            '    *"$new_service"*) exit 0 ;;\n'
            '    ""|null) updated=$new_service ;;\n'
            '    *) updated="$existing:$new_service" ;;\n'
            'esac\n'
            '/system/bin/settings put secure enabled_accessibility_services "$updated"\n'
        )
    os.chmod(script_path, 0o755)
    subprocess.run(["chown", "root:2000", script_path])
    subprocess.run(["setfattr", "-n", "security.selinux", "-v", "u:object_r:system_file:s0", script_path])

# Qualcomm IMS (org.codeaurora.ims) taken from the Hisense A9 stock firmware, laid out as system_ext/... and
# product/... It is proprietary, so it is not in git; without it the GSI cannot send or receive SMS on LTE,
# because the A9 modem registers with IMS by itself there and Android then sends every SMS over IMS.
STOCK_IMS_DIR = "../stock_ims"

# The GSI policy does not let the app reach the vendor IImsRadio HAL. These three were enough on the phone;
# reads of vendor_ims_prop and vendor_radio_prop stay denied without harm.
STOCK_IMS_SEPOLICY = (
    "(allow platform_app hal_telephony_hwservice (hwservice_manager (find)))\n"
    "(allow platform_app hal_telephony_server (binder (call transfer)))\n"
    "(allow hal_telephony_server platform_app (binder (call transfer)))\n"
)

# Without an IMS APN the modem never registers. Only Tele2 Russia (250 20) is tested.
STOCK_IMS_APN = (
    '    <apn mcc="250" mnc="20" carrier="TELE2 IMS" apn="ims" carrier_id="1028" type="ims" '
    'protocol="IPV4V6" roaming_protocol="IPV6" modem_cognitive="true" />\n'
)

# While VoLTE is off Android leaves IMS off, and SMS over IMS needs it on. Enabled 20 s after boot as tested.
STOCK_IMS_RC = (
    "on property:sys.boot_completed=1\n"
    "    exec_background u:r:phhsu_daemon:s0 root -- /system/bin/sh -c "
    "\"sleep 20; /system/bin/cmd phone ims enable -s 0; /system/bin/cmd phone ims enable -s 1\"\n"
)

def make_system_dir(path, secontext = "u:object_r:system_file:s0"):
    if not os.path.isdir(path):
        os.mkdir(path, 0o755)
        subprocess.run(["chown", "root:root", path])
        subprocess.run(["setfattr", "-n", "security.selinux", "-v", secontext, path])

def stock_ims_secontext(path):
    if os.path.basename(os.path.dirname(path)) in ("lib", "lib64"):
        return "u:object_r:system_lib_file:s0"
    return "u:object_r:system_file:s0"

def install_stock_ims():
    if not os.path.isdir(STOCK_IMS_DIR):
        logging.warning(f"{STOCK_IMS_DIR} doesn't exist: skipping IMS, SMS won't work on LTE.")
        return
    logging.info("Installing stock IMS...")
    for root, dirs, files in os.walk(STOCK_IMS_DIR):
        target_root = os.path.join("d/system", os.path.relpath(root, STOCK_IMS_DIR))
        for name in dirs:
            target = os.path.join(target_root, name)
            make_system_dir(target, stock_ims_secontext(os.path.join(target, "x")))
        for name in files:
            target = os.path.join(target_root, name)
            replace_file(target, src = os.path.join(root, name), secontext = stock_ims_secontext(target))

    with open("d/system/system_ext/etc/selinux/system_ext_sepolicy.cil", "a") as file:
        file.write(STOCK_IMS_SEPOLICY)

    apns_path = "d/system/product/etc/apns-conf.xml"
    with open(apns_path, "r") as file:
        apns = file.read()
    if 'apn="ims" carrier_id="1028"' not in apns:
        with open(apns_path, "w") as file:
            file.write(apns.replace("</apns>", STOCK_IMS_APN + "</apns>"))

    rc_path = "d/system/etc/init/a9_stock_ims.rc"
    with open(rc_path, "w") as file:
        file.write(STOCK_IMS_RC)
    os.chmod(rc_path, 0o644)
    subprocess.run(["chown", "root:root", rc_path])
    subprocess.run(["setfattr", "-n", "security.selinux", "-v", "u:object_r:system_file:s0", rc_path])

# The kernel starts with USB OTG disabled on every boot; the stock firmware let a Hisense system app
# turn it on, and a GSI has no such app.
ENABLE_OTG_ENTRY = "    exec_background u:r:phhsu_daemon:s0 root -- /system/bin/sh -c \"echo 0 > /sys/debug_control/type_c_disable_otg\"\n"

# `cmd phone ...` run as phhsu_daemon does its work, then never exits: the phone process is denied the
# binder call that returns the result. Hit by `cmd phone ims enable` at boot and `svc data` in the daemon.
PHHSU_DAEMON_SEPOLICY = "(allow radio phhsu_daemon (binder (call transfer)))\n"

def allow_phone_to_answer_phhsu_daemon():
    policy_path = "d/system/system_ext/etc/selinux/system_ext_sepolicy.cil"
    with open(policy_path, "r") as file:
        policy = file.read()
    if PHHSU_DAEMON_SEPOLICY not in policy:
        with open(policy_path, "a") as file:
            file.write(PHHSU_DAEMON_SEPOLICY)

def update_vndk_rc():
    logging.info("Updating vndk init script...")
    install_enable_accessibility_script()
    allow_phone_to_answer_phhsu_daemon()
    vndk_rc_path = "d/system/etc/init/vndk.rc"
    with open(vndk_rc_path, "r") as file:
        lines = file.readlines()

    service_entries = [
        "    exec_background u:r:phhsu_daemon:s0 root -- /system/bin/cmd overlay enable me.phh.treble.overlay.misc.aod_systemui\n",
        "    exec_background u:r:phhsu_daemon:s0 root -- /system/bin/service call SurfaceFlinger 1008 i32 1\n",
        "    start a9_eink_server\n",
        f"    exec_background u:r:phhsu_daemon:s0 root -- /system/bin/sh {ENABLE_ACCESSIBILITY_SCRIPT}\n",
        "    exec_background u:r:phhsu_daemon:s0 root -- /system/bin/appops set com.lmqr.ha9_comp_service SYSTEM_ALERT_WINDOW allow\n",
        "    exec_background u:r:phhsu_daemon:s0 root -- /system/bin/chmod 444 /sys/class/leds/aw99703-bl-1/brightness\n",
        "    exec_background u:r:phhsu_daemon:s0 root -- /system/bin/chmod 444 /sys/class/leds/aw99703-bl-2/brightness\n",
        "    exec_background u:r:phhsu_daemon:s0 root -- /system/bin/chown root:root /sys/class/leds/aw99703-bl-1/brightness\n",
        "    exec_background u:r:phhsu_daemon:s0 root -- /system/bin/chown root:root /sys/class/leds/aw99703-bl-2/brightness\n",
        "    exec_background u:r:phhsu_daemon:s0 root -- /system/bin/chcon u:object_r:sysfs_leds:s0 /sys/class/backlight/aw99703-bl-1/brightness\n",
        "    exec_background u:r:phhsu_daemon:s0 root -- /system/bin/chcon u:object_r:sysfs_leds:s0 /sys/class/backlight/aw99703-bl-2/brightness\n",
        "    exec_background u:r:phhsu_daemon:s0 root -- /system/bin/chmod 444 /sys/class/leds/ktd3137-bl-3/brightness\n",
        "    exec_background u:r:phhsu_daemon:s0 root -- /system/bin/chmod 444 /sys/class/leds/ktd3137-bl-4/brightness\n",
        "    exec_background u:r:phhsu_daemon:s0 root -- /system/bin/chown root:root /sys/class/leds/ktd3137-bl-3/brightness\n",
        "    exec_background u:r:phhsu_daemon:s0 root -- /system/bin/chown root:root /sys/class/leds/ktd3137-bl-4/brightness\n",
        "    exec_background u:r:phhsu_daemon:s0 root -- /system/bin/chcon u:object_r:sysfs_leds:s0 /sys/class/backlight/ktd3137-bl-3/brightness\n",
        "    exec_background u:r:phhsu_daemon:s0 root -- /system/bin/chcon u:object_r:sysfs_leds:s0 /sys/class/backlight/ktd3137-bl-4/brightness\n",
        "    exec_background u:r:phhsu_daemon:s0 root -- /system/bin/sh -c \"if [ ! -f /data/local/tmp/reset_carriers_done ]; then /system/bin/touch /data/local/tmp/reset_carriers_done; /system/bin/content delete --uri content://telephony/carriers/restore; fi\"\n",
        "    exec_background u:r:phhsu_daemon:s0 root -- /system/bin/sh -c \"if [ ! -f /data/local/tmp/disable_ambient_display ]; then /system/bin/touch /data/local/tmp/disable_ambient_display; /system/bin/settings put secure doze_enabled 0; fi\"\n",
        ENABLE_OTG_ENTRY,
    ]

    found_boot_completed = False

    with open(vndk_rc_path, "w") as file:
        if not any("service a9_eink_server /system/bin/a9_eink_server" in line for line in lines):
            file.write("service a9_eink_server /system/bin/a9_eink_server\n    disabled\n\n")

        for line in lines:
            file.write(line)
            if not found_boot_completed and "on property:sys.boot_completed=1" in line:
                found_boot_completed = True
                for entry in service_entries:
                    if entry not in lines:
                        file.write(entry)

        if not any("on property:sys.linevibrator_open=*" in line for line in lines):
            file.write("\non property:sys.linevibrator_open=*\n")
            file.write("    write /sys/class/backlight/ktd3137-bl-3/brightness ${sys.linevibrator_open}\n")
            file.write("    write /sys/class/backlight/aw99703-bl-1/brightness ${sys.linevibrator_open}\n\n")

        if not any("on property:sys.linevibrator_short=*" in line for line in lines):
            file.write("\non property:sys.linevibrator_short=*\n")
            file.write("    write /sys/class/backlight/ktd3137-bl-4/brightness ${sys.linevibrator_short}\n")
            file.write("    write /sys/class/backlight/aw99703-bl-2/brightness ${sys.linevibrator_short}\n\n")

INK_KEYBOARD_APK = "../InkKeyboard.apk"
INK_APPS_DIR = "../ink_apps"
# Each app from AndreyGladkov/ink-phone, as ink_apps/<name>.apk, with the stock apps it takes the place of.
INK_APPS = {
    "InkLauncher": [],
    "InkPhone": ["d/system/product/priv-app/Dialer"],
    "InkMessages": ["d/system/product/app/messaging"],
    "InkClock": ["d/system/product/app/DeskClock"],
    "InkCalculator": ["d/system/product/app/ExactCalculator"],
    "InkCalendar": ["d/system/product/app/Etar"],
    "InkGallery": ["d/system/product/app/Glimpse", "d/system/product/app/Gallery2"],
}
# Apps installed into priv-app, with the privileged permissions they request: Android refuses to boot
# with a privileged app whose privileged permissions are not listed. Ink Launcher must be privileged for
# Android to keep the priority of its home filter, which makes it the default over Trebuchet.
INK_PRIVILEGED_APPS = {
    "InkLauncher": ("io.github.andreygladkov.inklauncher", ["android.permission.PACKAGE_USAGE_STATS"]),
}
# Runtime permissions Android grants to these system apps on first boot, which the user can still revoke.
INK_DEFAULT_PERMISSIONS = {
    "io.github.andreygladkov.inkgallery": ["android.permission.READ_MEDIA_IMAGES", "android.permission.READ_MEDIA_VIDEO"],
    "io.github.andreygladkov.inkclock": ["android.permission.POST_NOTIFICATIONS"],
    "io.github.andreygladkov.inkcalendar": ["android.permission.READ_CALENDAR", "android.permission.WRITE_CALENDAR",
                                            "android.permission.POST_NOTIFICATIONS"],
}
# Apps the user may uninstall. Android cannot uninstall an app in /system, so these are installed
# into /data on boot, each once: one the user uninstalled stays uninstalled after an update. Default
# permissions apply only to system apps, so these get theirs granted right after the install.
INK_PRELOAD_APPS = {
    "InkWeather": ("io.github.andreygladkov.inkweather", []),
    "InkTasks": ("io.github.andreygladkov.inktasks", ["android.permission.POST_NOTIFICATIONS"]),
}
INK_PRELOAD_DIR = "/system/etc/ink-preload"
INK_PRELOAD_SCRIPT = "/system/bin/a9-ink-preload.sh"

def install_system_app(name, apk, replaces, privileged = False):
    for stock_dir in replaces:
        shutil.rmtree(stock_dir, ignore_errors = True)
        for overlay in glob.glob(f"d/system/product/overlay/{os.path.basename(stock_dir)}__*.apk"):
            os.remove(overlay)

    app_dir = f"d/system/product/{'priv-app' if privileged else 'app'}/{name}"
    lib_dir = os.path.join(app_dir, "lib", "arm64")
    make_system_dir(app_dir)
    replace_file(os.path.join(app_dir, f"{name}.apk"), src = apk)

    # APKs keep their native libraries compressed, and Android extracts them only for apps
    # installed into /data, so a copy in /system needs them unpacked next to it.
    with zipfile.ZipFile(apk) as archive:
        libs = [entry for entry in archive.namelist()
                if entry.startswith("lib/arm64-v8a/") and entry.endswith(".so")]
        if not libs:
            return
        for path in (os.path.dirname(lib_dir), lib_dir):
            make_system_dir(path)
        extracted_dir = f"{name}-libs"
        os.makedirs(extracted_dir, exist_ok = True)
        for entry in libs:
            extracted = os.path.join(extracted_dir, os.path.basename(entry))
            with archive.open(entry) as src, open(extracted, "wb") as dst:
                shutil.copyfileobj(src, dst)
            replace_file(os.path.join(lib_dir, os.path.basename(entry)), src = extracted)
        shutil.rmtree(extracted_dir)

def install_ink_keyboard():
    if not os.path.isfile(INK_KEYBOARD_APK):
        logging.warning(f"{INK_KEYBOARD_APK} doesn't exist: keeping the AOSP keyboard.")
        return
    logging.info("Replacing the AOSP keyboard with Ink Keyboard...")
    install_system_app("InkKeyboard", INK_KEYBOARD_APK, ["d/system/product/app/LatinIME"])

def install_ink_apps():
    missing = [name for name in [*INK_APPS, *INK_PRELOAD_APPS]
               if not os.path.isfile(os.path.join(INK_APPS_DIR, f"{name}.apk"))]
    if missing:
        logging.warning(f"{INK_APPS_DIR} lacks {', '.join(missing)}: keeping the stock apps.")
        return
    logging.info("Replacing the stock apps with the Ink apps...")
    for name, replaces in INK_APPS.items():
        install_system_app(name, os.path.join(INK_APPS_DIR, f"{name}.apk"), replaces,
                           privileged = name in INK_PRIVILEGED_APPS)
    for package, permissions in INK_PRIVILEGED_APPS.values():
        allow_privileged_permissions(package, permissions)
    grant_default_permissions()
    replace_file("d/system/product/overlay/a9-eink-ink-apps.apk")
    replace_file("d/system/product/overlay/a9-eink-ink-launcher.apk")
    replace_file("d/system/product/overlay/a9-eink-ink-telecom.apk")
    install_ink_preload_apps()

def allow_privileged_permissions(package, permissions):
    path = f"d/system/product/etc/permissions/privapp-permissions-{package}.xml"
    make_system_dir(os.path.dirname(path))
    with open(path, "w") as file:
        file.write(
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<permissions>\n'
            f'    <privapp-permissions package="{package}">\n'
            + "".join(f'        <permission name="{permission}" />\n' for permission in permissions) +
            '    </privapp-permissions>\n'
            '</permissions>\n'
        )
    os.chmod(path, 0o644)
    subprocess.run(["chown", "root:root", path])
    subprocess.run(["setfattr", "-n", "security.selinux", "-v", "u:object_r:system_file:s0", path])

def grant_default_permissions():
    path = "d/system/product/etc/default-permissions/default-permissions-ink.xml"
    make_system_dir(os.path.dirname(path))
    with open(path, "w") as file:
        file.write('<?xml version="1.0" encoding="utf-8"?>\n<exceptions>\n')
        for package, permissions in INK_DEFAULT_PERMISSIONS.items():
            file.write(f'    <exception package="{package}">\n')
            file.writelines(f'        <permission name="{permission}" fixed="false" />\n' for permission in permissions)
            file.write('    </exception>\n')
        file.write('</exceptions>\n')
    os.chmod(path, 0o644)
    subprocess.run(["chown", "root:root", path])
    subprocess.run(["setfattr", "-n", "security.selinux", "-v", "u:object_r:system_file:s0", path])

def install_ink_preload_apps():
    make_system_dir(f"d{INK_PRELOAD_DIR}")
    for name in INK_PRELOAD_APPS:
        replace_file(f"d{INK_PRELOAD_DIR}/{name}.apk", src = os.path.join(INK_APPS_DIR, f"{name}.apk"))

    script_path = f"d{INK_PRELOAD_SCRIPT}"
    with open(script_path, "w") as file:
        file.write(
            '#!/system/bin/sh\n'
            # pm install fails while the user's storage is still locked behind the PIN
            'until [ "$(getprop sys.user.0.ce_available)" = true ]; do sleep 10; done\n'
        )
        for name, (package, permissions) in INK_PRELOAD_APPS.items():
            marker = f"persist.sys.ink.preloaded.{name}"
            file.write(
                f'if [ "$(getprop {marker})" != 1 ]; then\n'
                f'    if /system/bin/pm path {package} >/dev/null 2>&1; then\n'
                f'        setprop {marker} 1\n'
                f'    elif /system/bin/pm install {INK_PRELOAD_DIR}/{name}.apk; then\n'
                + "".join(f'        /system/bin/pm grant {package} {permission}\n' for permission in permissions) +
                f'        setprop {marker} 1\n'
                f'    fi\n'
                f'fi\n'
            )
    os.chmod(script_path, 0o755)
    subprocess.run(["chown", "root:2000", script_path])
    subprocess.run(["setfattr", "-n", "security.selinux", "-v", "u:object_r:system_file:s0", script_path])

    rc_path = "d/system/etc/init/a9_ink_preload.rc"
    with open(rc_path, "w") as file:
        file.write(
            "on property:sys.boot_completed=1\n"
            f"    exec_background u:r:phhsu_daemon:s0 root -- /system/bin/sh {INK_PRELOAD_SCRIPT}\n"
        )
    os.chmod(rc_path, 0o644)
    subprocess.run(["chown", "root:root", rc_path])
    subprocess.run(["setfattr", "-n", "security.selinux", "-v", "u:object_r:system_file:s0", rc_path])

def main():
    subprocess.run(['apktool', '--version'], check=True)
    if len(sys.argv) != 2:
        logging.error("Usage: sudo python patch_system_img.py [/path/to/system.img]")
        exit_now(1)

    src_file = os.path.abspath(sys.argv[1])
    if not os.path.exists(src_file):
        logging.error(f"File not found: {src_file}")
        exit_now(1)

    if not os.path.exists("TMP"):
        os.makedirs("TMP")
    os.chdir("TMP")

    shutil.copy(src_file, 's-ab-raw.img')
    os.makedirs('d', exist_ok=True)
    run_command('e2fsck -y -f s-ab-raw.img')
    run_command('resize2fs s-ab-raw.img 5000M')
    run_command('e2fsck -E unshare_blocks -y -f s-ab-raw.img')

    with MountImage('s-ab-raw.img', 'd'):
        platform_key_matches = gsi_signed_with_platform_key("d/system/framework/framework-res.apk")
        if platform_key_matches:
            replace_file("d/system/priv-app/TrebleApp/TrebleApp.apk")
        else:
            logging.warning(
                "GSI is not signed with ../platform.x509.pem: skipping TrebleApp, SystemUI and Dialer, "
                "because platform apps signed with another key make system_server abort on boot."
            )
        replace_file("d/system/product/overlay/treble-overlay-Hisense-HLTE556N.apk")
        replace_file("d/system/product/overlay/a9-eink-statusbar-icons.apk")
        replace_file("d/system/product/overlay/a9-eink-battery-text.apk")
        replace_file("d/system/bin/a9_eink_server", perms = 0o755, owner = "root:2000", secontext = "u:object_r:phhsu_exec:s0")
        replace_file("d/system/priv-app/a9service.apk")
        replace_file("d/system/priv-app/org.fdroid.fdroid.privileged.apk")
        replace_file("d/system/priv-app/com.google.android.gms.apk")
        replace_file("d/system/priv-app/com.android.vending.apk")
        replace_file("d/system/app/F-Droid.apk")
        replace_file("d/system/app/ims-caf-u.apk")
        replace_file("d/system/etc/hosts")
        install_ink_keyboard()
        install_ink_apps()
        update_build_prop()
        if platform_key_matches:
            if os.path.isdir("d/system/product/priv-app/Dialer"):
                try:
                    patch_CallUI()
                except subprocess.CalledProcessError:
                    logging.warning('Dialer app patching error, skipping.')
            patch_systemui()
        if os.path.isfile("d/system/product/app/messaging/messaging.apk"):
            try:
                patch_Messaging()
            except subprocess.CalledProcessError:
                logging.warning('messaging app patching error, skipping.')
        patch_services_jar()
        update_vndk_rc()
        install_stock_ims()

    run_command("e2fsck -f -y s-ab-raw.img || true")
    run_command("resize2fs -M s-ab-raw.img")

    os.rename("s-ab-raw.img", "system_patched.img")
    shutil.move("system_patched.img", "../system_patched.img")
    run_command('zip -r ../hisensea9_magisk_module.zip *', cwd="../magisk_module")

    logging.info("Process completed. The patched system image is system_patched.img")

if __name__ == "__main__":
    main()