#!/usr/bin/env python
# -*- coding: utf-8 -*-

import uuid
import os
import time
import configparser
import logging
import threading
import traceback
from datetime import datetime
from pathlib import Path
from threading import Lock
from flask import Flask, request, jsonify, send_file, abort
from flask_cors import CORS
from DrissionPage import ChromiumPage, ChromiumOptions

# 配置日志
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[
        logging.FileHandler('vectorizer_app.log', encoding='utf-8'),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger(__name__)

class VectorizerTask:
    """Vectorizer处理任务"""
    def __init__(self, taskid: int, inputpath: str, outputpath: str):
        self.taskid = taskid
        self.inputpath = inputpath
        self.outputpath = outputpath

class VectorizerProcessor:
    """Vectorizer图片矢量化处理器"""
    
    def __init__(self, config_file='config.ini'):
        """初始化处理器"""
        self.config = self._load_config(config_file)
        self.page = None
        self.processing = False
        self.lock = Lock()
        
        # 初始化共享数据结构
        self.tasks_queue = []
        self.success_info = {}
        self.completed_tasks = {}  # 存储已完成任务的输出路径
        
        # 设置文件夹
        self._setup_folders()
        
        # 初始化浏览器
        self._init_browser()
        
        # 启动工作线程
        self.worker_thread = threading.Thread(target=self._work_loop, name="Vectorizer-Worker")
        self.worker_thread.daemon = True
        self.worker_thread.start()
        
        logger.info("Vectorizer处理器初始化完成")
    
    def _load_config(self, config_file):
        """加载配置文件"""
        if not os.path.exists(config_file):
            self._create_default_config(config_file)
        
        config = configparser.ConfigParser()
        config.read(config_file, encoding='utf-8')
        return config
    
    def _create_default_config(self, config_file):
        """创建默认配置文件"""
        config = configparser.ConfigParser()
        config.add_section('settings')
        config.set('settings', 'browser_port', '9222')
        config.set('settings', 'timeout', '60')
        config.set('settings', 'temp_folder', 'temp')
        
        with open(config_file, 'w', encoding='utf-8') as f:
            config.write(f)
        logger.info(f"已创建默认配置文件: {config_file}")
    
    def _setup_folders(self):
        """设置文件夹"""
        self.temp_folder = self.config.get('settings', 'temp_folder')
        os.makedirs(self.temp_folder, exist_ok=True)
    
    def _init_browser(self):
        """初始化浏览器"""
        try:
            browser_port = self.config.getint('settings', 'browser_port')
            
            co = ChromiumOptions()
            co.set_address(f"127.0.0.1:{browser_port}")
            
            self.page = ChromiumPage(co)
            self.page.set.download_path(self.temp_folder)
            self.page.set.timeouts(self.config.getint('settings', 'timeout'))
            
            logger.info("Vectorizer浏览器初始化成功")
            
        except Exception as e:
            logger.error(f"浏览器初始化失败: {e}")
            raise
    
    def get_success_info(self):
        """获取处理结果信息"""
        with self.lock:
            return self.success_info.copy()
    
    def add_task(self, inputpath: str, outputpath: str) -> int:
        """添加处理任务"""
        taskid = int(time.time() * 1000)  # 使用时间戳作为任务ID
        task = VectorizerTask(taskid, inputpath, outputpath)
        
        with self.lock:
            self.tasks_queue.append(task)
        
        logger.info(f"添加任务 {taskid}: {inputpath}")
        return taskid
    
    def get_status(self):
        """获取系统状态"""
        with self.lock:
            return {
                "queue_size": len(self.tasks_queue),
                "processing": self.processing,
                "completed_tasks": len(self.success_info)
            }
    
    def _work_loop(self):
        """工作循环"""
        logger.info("Vectorizer工作线程开始")
        
        while True:
            task = None
            
            # 获取任务
            with self.lock:
                if len(self.tasks_queue) > 0:
                    task = self.tasks_queue.pop(0)
                    self.processing = True
            
            if task is None:
                with self.lock:
                    self.processing = False
                time.sleep(0.5)
                continue
            
            # 处理任务
            try:
                logger.info(f"开始处理任务 {task.taskid}")
                code = self._run_task(task)
                message = "处理成功"
                logger.info(f"任务 {task.taskid} 处理成功")
            except Exception as e:
                code = -1
                message = f"处理失败: {str(e)}"
                logger.error(f"任务 {task.taskid} 处理失败: {e}")
                logger.error(f"错误详情: {traceback.format_exc()}")
            
            # 保存结果
            with self.lock:
                self.success_info[task.taskid] = {
                    "code": code, 
                    "message": message
                }
                # 如果处理成功，记录输出文件路径
                if code == 0:
                    self.completed_tasks[task.taskid] = task.outputpath
                self.processing = False
    
    def _run_task(self, task):
        """执行单个任务"""
        logger.info(f"开始处理任务 {task.taskid}: {task.inputpath}")
        
        # 刷新页面，重新加载Vectorizer.ai（参考原始代码）
        logger.info("刷新Vectorizer.ai页面...")
        self.page.get('https://vectorizer.ai/')
        time.sleep(3)
        if self.page.ele('Create Account',timeout=5):
            logger.info("登录已失效...")
            self.page.ele('Log In').click()
            time.sleep(3)
            iframe = self.page.get_frame(1,timeout=15)
            iframe.ele('#login_email').input('sdm288566772@gmail.com')
            iframe.ele('#login_password').input('gg28856677.')
            iframe.ele('text:Log In »').click()
            time.sleep(5)
            if self.page.ele('Create Account',timeout=5):
                logger.info("登录已失效...")
                return False
        # 上传图片
        logger.info("上传图片到Vectorizer.ai")
        try:
            # 尝试找到拖拽区域
            drop_area = self.page.ele('DRAG IMAGE HERE TO BEGIN', timeout=15)
            if not drop_area:
                # 如果没有找到拖拽区域，尝试找上传按钮
                upload_button = self.page.ele('PICK IMAGE TO VECTORIZE', timeout=15)
                if upload_button:
                    upload_button.click.to_upload(task.inputpath)
                else:
                    raise Exception("找不到上传区域或上传按钮")
            else:
                drop_area.click.to_upload(task.inputpath)
            
            logger.info("图片已上传，等待处理...")
            time.sleep(5)
        except Exception as e:
            raise Exception(f"上传图片失败: {e}")

        _ele = self.page.ele('Cancel',timeout=10)
            
        if _ele:
            _ele = _ele.after('Ok')
            if _ele:
                _ele.click(by_js=True)

        # 等待处理完成
        logger.info("等待Vectorizer.ai处理图片...")
        try:
            download_button = self.page.ele('#App-DownloadLink', timeout=600)
            if not download_button:
                raise Exception("处理超时，未找到下载按钮")
            
            # 等待下载按钮可用 - 使用与原始代码相同的逻辑
            logger.info("找到下载按钮，等待按钮可用...")
            for retry in range(60):
                time.sleep(2)
                logger.debug(f"第 {retry+1} 次检查下载按钮状态...")
                if download_button.states.has_rect and not download_button.states.is_covered:
                    logger.info("下载按钮已可用")
                    break
                # 尝试重新获取下载按钮
                if retry % 10 == 9:  # 每10次重新获取一次
                    logger.info("重新获取下载按钮...")
                    download_button = self.page.ele('#App-DownloadLink', timeout=10)
                    if not download_button:
                        raise Exception("下载按钮消失了")
            else:
                raise Exception("处理超时，下载按钮不可用")
            
            logger.info("图片处理完成，准备下载")
        except Exception as e:
            raise Exception(f"等待处理完成失败: {e}")
        
        # 下载处理后的图片 - 使用与原始代码相同的逻辑
        try:
            # 点击下载按钮
            self.page.ele('#App-DownloadLink', timeout=15).click()
            
            # 选择EPS格式
            self.page.ele('#file_format_eps').click()
            time.sleep(3)
            
            # 设置下载文件名
            filename = Path(task.inputpath).stem + '.eps'
            self.page.set.download_file_name(filename)
            
            time.sleep(3)
            if self.page.ele('Create Account',timeout=5):
                logger.info("登录已失效...")
                self.page.ele('Log In').click()
                time.sleep(3)
                iframe = self.page.get_frame(1,timeout=15)
                iframe.ele('#login_email').input('sdm288566772@gmail.com')
                iframe.ele('#login_password').input('gg28856677.')
                iframe.ele('text:Log In »').click()
                time.sleep(5)
                if self.page.ele('Create Account',timeout=5):
                    logger.info("登录已失效...")
                    return False
                    
            # 点击下载
            submit_button = self.page.ele(' DOWNLOAD')
            submit_button.click()
            
            # 等待下载完成
            self.page.wait.download_begin()  # 等待下载开始
            self.page.wait.downloads_done()  # 等待所有任务结束
            
            # 移动文件到指定位置
            downloaded_file = os.path.join(self.temp_folder, filename)
            if os.path.exists(downloaded_file):
                # 如果输出路径目录不存在，创建它
                os.makedirs(os.path.dirname(task.outputpath), exist_ok=True)
                
                # 移动文件
                if os.path.exists(task.outputpath):
                    os.remove(task.outputpath)
                os.rename(downloaded_file, task.outputpath)
                
                logger.info(f"图片已保存到: {task.outputpath}")
                return 0
            else:
                raise Exception("下载文件不存在")
                
        except Exception as e:
            raise Exception(f"下载处理后的图片失败: {e}")

# 创建全局处理器实例
processor = VectorizerProcessor()

# 创建Flask应用
app = Flask(__name__)
CORS(app)

@app.route('/add_task', methods=['POST'])
def add_task():
    """添加处理任务"""
    try:
        if 'file' not in request.files:
            return jsonify({"code": -1, "message": "没有上传文件"})
        
        file = request.files['file']
        if file.filename == '':
            return jsonify({"code": -1, "message": "文件名为空"})
        
        # 保存上传的文件
        filename = str(uuid.uuid4()) + os.path.splitext(file.filename)[1]
        input_path = os.path.join(processor.temp_folder, filename)
        file.save(input_path)
        
        # 设置输出路径
        output_filename = str(uuid.uuid4()) + '.eps'
        output_path = os.path.join(processor.temp_folder, output_filename)
        
        # 添加任务
        taskid = processor.add_task(input_path, output_path)
        
        return jsonify({"code": 0, "id": taskid, "taskid": taskid})  # 兼容美图API格式
        
    except Exception as e:
        logger.error(f"添加任务失败: {e}")
        return jsonify({"code": -1, "message": str(e)})

@app.route('/try_get', methods=['GET'])
def try_get():
    """查询任务状态"""
    try:
        # 兼容两种参数名
        taskid = request.args.get('taskid') or request.args.get('id')
        if not taskid:
            return jsonify({"code": -1, "message": "缺少任务ID参数"})
        
        taskid = int(taskid)
        
        if taskid in processor.success_info:
            result = processor.success_info[taskid]
            return jsonify(result)
        else:
            return jsonify({"code": 1, "message": "任务处理中"})
            
    except Exception as e:
        logger.error(f"查询任务状态失败: {e}")
        return jsonify({"code": -1, "message": str(e)})

@app.route('/get_image', methods=['GET'])
def get_image():
    """下载处理后的图片"""
    try:
        # 兼容两种参数名
        taskid = request.args.get('taskid') or request.args.get('id')
        if not taskid:
            abort(400)
        
        taskid = int(taskid)
        
        if taskid not in processor.success_info:
            abort(404)
        
        result = processor.success_info[taskid]
        if result["code"] != 0:
            abort(404)
        
        # 从完成的任务中查找对应的输出文件路径
        # 由于任务完成后不在队列中，我们需要存储任务信息
        with processor.lock:
            if hasattr(processor, 'completed_tasks') and taskid in processor.completed_tasks:
                output_path = processor.completed_tasks[taskid]
                if os.path.exists(output_path):
                    return send_file(output_path, as_attachment=True)
        
        abort(404)
        
    except Exception as e:
        logger.error(f"下载图片失败: {e}")
        abort(500)

@app.route('/status', methods=['GET'])
def get_system_status():
    """获取系统状态"""
    try:
        status = processor.get_status()
        return jsonify({"code": 0, "data": status})
    except Exception as e:
        logger.error(f"获取系统状态失败: {e}")
        return jsonify({"code": -1, "message": str(e)})

if __name__ == '__main__':
    logger.info("启动Vectorizer服务器...")
#    app.run(debug=False, host="0.0.0.0", port=8090, ssl_context='adhoc')
    app.run(debug=False, host="0.0.0.0", port=7090)
