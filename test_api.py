#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""
Vectorizer服务 - 简单API测试
"""

import requests
import urllib3

# 禁用SSL警告
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# 服务器地址
BASE_URL = "http://127.0.0.1:7090"
def test_status():
    """测试状态接口"""
    print("🔍 测试状态接口...")
    try:
        response = requests.get(f"{BASE_URL}/status", verify=False, timeout=10)
        print(f"✅ 状态码: {response.status_code}")
        print(f"✅ 响应: {response.text}")
        return True
    except Exception as e:
        print(f"❌ 失败: {e}")
        return False

def test_upload(image_path):
    """测试上传接口"""
    print(f"📤 测试上传: {image_path}")
    try:
        with open(image_path, 'rb') as f:
            files = {'file': f}
            response = requests.post(f"{BASE_URL}/add_task", files=files, verify=False, timeout=30)
        
        print(f"✅ 状态码: {response.status_code}")
        print(f"✅ 响应: {response.text}")
        
        if response.status_code == 200:
            result = response.json()
            if result.get('code') == 0:
                return result.get('id') or result.get('taskid')
        return None
    except Exception as e:
        print(f"❌ 失败: {e}")
        return None

if __name__ == '__main__':
    print("=== Vectorizer API 测试 ===\n")
    
    # 测试状态
    if test_status():
        print("\n🎉 API连接正常！")
        print(f"📋 服务地址: {BASE_URL}")
        print("📋 可以开始上传图片进行处理")
    else:
        print("\n❌ API连接失败，请检查服务是否启动") 