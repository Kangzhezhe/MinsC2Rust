import json
from clang_callgraph import get_c_functions_name
from AST_test import content_extract
import sys,os
import configparser
sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), os.path.pardir)))
from func_result import output_process_re
from parse_config import get_project_kind, read_config
from merge_c_h import get_last_source_id_map, process_files
from src.pipeline.compile_targets import prepare_compile_target
import shutil
from source_split import split_no_test_dir_sources


def _write_normalized_compile_commands(cfg):
    resolution = prepare_compile_target(cfg)
    return (
        os.path.join(cfg["Paths"]["tmp_dir"], "compile_commands.normalized.json"),
        resolution.source_root,
    )

def clear_directory(directory_path):
    """清空指定目录的内容，但保留目录本身。"""
    if not os.path.exists(directory_path):
        os.makedirs(directory_path)  # 如果目录不存在，则创建
    else: 
        for item in os.listdir(directory_path):
            item_path = os.path.join(directory_path, item)
            if os.path.isfile(item_path) or os.path.islink(item_path):
                os.unlink(item_path)  # 删除文件或符号链接
            elif os.path.isdir(item_path):
                shutil.rmtree(item_path)  # 删除子目录

if __name__ == "__main__":
    if len(sys.argv) != 2:
        print("Usage: python makejson.py <config_path>")
        sys.exit(1)
    config_path = sys.argv[1]

    cfg = read_config(config_path)
    project_kind = get_project_kind(cfg)
    src_dir = cfg['Paths'].get('src_dir','')
    test_dir = cfg['Paths'].get('test_dir','')
    func_result_dir = cfg['Paths']['func_result_dir']
    tmp_dir = cfg['Paths']['tmp_dir']
    compile_commands_path = cfg['Paths']['compile_commands_path']
    os.makedirs(func_result_dir, exist_ok=True)

    normalized_compile_commands_path, source_root = _write_normalized_compile_commands(cfg)
    process_files(
        normalized_compile_commands_path,
        tmp_dir,
        source_root=source_root,
    )
    source_id_map = get_last_source_id_map()
    
    # 获取函数名称
    get_c_functions_name(src_dir, # 函数内容
                         os.path.join(func_result_dir,'new_src.json'), # 函数名称保存
                         normalized_compile_commands_path,
                         source_id_map=source_id_map) # 编译命令路径

    # 函数名正则化
    output_process_re.process_file_func_name(os.path.join(func_result_dir,'new_src.json'), # 未处理json格式
                                             os.path.join(func_result_dir,'new_src_processed.json')) # 正则化处理后文件路径

    # 函数内容分割到json
    content_extract(os.path.join(func_result_dir,'new_src_processed.json'), # 函数名称
                    os.path.join(tmp_dir,"src"), # 函数内容
                    os.path.join(tmp_dir,"src_json"))   # 函数分割保存

    if test_dir != '':
        # 获取函数名称
        get_c_functions_name(test_dir, # 函数内容
                            os.path.join(func_result_dir,"new_test.json"), # 函数名称保存
                            normalized_compile_commands_path,
                            is_test=True,
                            source_id_map=source_id_map) # 编译命令路径
        # 函数名正则化
        
        output_process_re.process_file_func_name(os.path.join(func_result_dir,"new_test.json"), # 未处理json格式
                                                os.path.join(func_result_dir,"new_test_processed.json")) # 正则化处理后文件路径

        # 函数内容分割到json
        content_extract(os.path.join(func_result_dir,"new_test_processed.json"), # 函数名称
                        os.path.join(tmp_dir,"test"), # 函数内容
                        os.path.join(tmp_dir,"test_json"))   # 函数分割保存

    else:
        with open(os.path.join(func_result_dir,'new_src_processed.json'), 'r') as json_file:
            data_src = json.load(json_file)[0]

        not_contains_main, contains_main = split_no_test_dir_sources(
            data_src,
            project_kind=project_kind,
        )

        with open(os.path.join(func_result_dir,'new_src_processed.json'), 'w') as json_file:
            json.dump([not_contains_main], json_file, indent=4)

        with open(os.path.join(func_result_dir,'new_test_processed.json'), 'w') as json_file:
            json.dump([contains_main], json_file, indent=4)


        clear_directory(os.path.join(tmp_dir, 'src_json'))
        clear_directory(os.path.join(tmp_dir, 'test_json'))


        content_extract(os.path.join(func_result_dir,'new_src_processed.json'), # 函数名称
                    os.path.join(tmp_dir,"src"), # 函数内容
                    os.path.join(tmp_dir,"src_json"))   # 函数分割保存
        
        content_extract(os.path.join(func_result_dir,'new_test_processed.json'), # 函数名称
                    os.path.join(tmp_dir,"src"), # 函数内容
                    os.path.join(tmp_dir,"test_json"))   # 函数分割保存


    with open(os.path.join(func_result_dir, 'new_test_processed.json'), 'r') as f:
        test_data = json.load(f)[0]
    
    with open(os.path.join(func_result_dir, 'new_src_processed.json'), 'r') as f:
        src_data = json.load(f)[0]
    
    # 分离测试文件和源文件
    actual_test_files = {}
    actual_src_files = {}
    
    # 从test_processed中分离
    for file_name, functions in test_data.items():
        if file_name.startswith('test-'):
            actual_test_files[file_name] = functions
        else:
            actual_src_files[file_name] = functions
    
    # 合并到src_data中
    src_data.update(actual_src_files)
    
    # 重新写入文件
    with open(os.path.join(func_result_dir, 'new_test_processed.json'), 'w') as f:
        json.dump([actual_test_files], f, indent=4)
    
    with open(os.path.join(func_result_dir, 'new_src_processed.json'), 'w') as f:
        json.dump([src_data], f, indent=4)
