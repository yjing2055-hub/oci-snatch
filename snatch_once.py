#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Oracle Cloud 免费实例抢机脚本 —— GitHub Actions 版 v2（循环重试 + 顺带抢小鸡）

v2 相对 v1 的变化：
  1. 循环重试：一次运行内按 SNATCH_LOOP_MINUTES（默认 0=单次尝试，工作流里设 50）
     循环尝试，每轮间隔约 45–75 秒随机抖动，不再"试一下就退出"。
  2. 顺带抢小鸡：每轮先试一次 VM.Standard.E2.1.Micro（免费小鸡，基本常年有货，
     不占 A1 免费额度），抢到后打印 MICRO_RESULT=SUCCESS，工作流单独开 Issue 通知，
     但不停止工作流——A1 大鸡继续抢。小鸡用途：先挂个小网站用着。

退出码约定（工作流靠它区分情况）：
  0  = A1 抢到了（或已存在且在运行）——工作流发 Issue 通知并自动停掉自己
  10 = 本轮没抢到（容量不足/限流/循环时间到）——正常情况，静默等下一轮
  1  = 真错误（认证失败、A1 额度上限、找不到子网/镜像）——工作流标红
  2  = 配置读不到（Secrets 没填好）

规格从环境变量读：
  OCI_OCPUS            A1 核数，默认 1（抢到后控制台升 2 核 / 12 GB）
  OCI_MEMORY_GB        A1 内存，默认 6
  SNATCH_LOOP_MINUTES  单次运行内循环分钟数，默认 0（单次尝试，兼容 v1 行为）
  SNATCH_MICRO         是否顺带抢小鸡，默认 1（开）

只使用甲骨文官方 Python SDK（oci），配置从 ~/.oci/config 读——
工作流会把仓库 Secrets 里的内容写到那里，私钥不经过任何人。
"""

import os
import sys
import time
import random
from datetime import datetime

try:
    import oci
except ImportError:
    print("缺少官方 oci 库（工作流会自动 pip install oci，本地跑请先安装）。")
    sys.exit(2)

from oci.core import ComputeClient, VirtualNetworkClient
from oci.identity import IdentityClient
from oci.core.models import (
    LaunchInstanceDetails,
    CreateVnicDetails,
    InstanceSourceViaImageDetails,
    LaunchInstanceShapeConfigDetails,
)
from oci.exceptions import ServiceError

SHAPE_A1 = "VM.Standard.A1.Flex"
NAME_A1 = "a1-nextcloud"
SHAPE_MICRO = "VM.Standard.E2.1.Micro"
NAME_MICRO = "e2-web"
SSH_PUBLIC_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEj0caCa4A54o/ybCeTwJuvT/MbRebGIHOkhsNyC6jFA hatch"

EXIT_OK = 0
EXIT_CAPACITY = 10
EXIT_ERROR = 1
EXIT_CONFIG = 2


def log(msg):
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def load_config():
    try:
        return oci.config.from_file()
    except Exception as e:
        print("读不到 ~/.oci/config：多半是仓库 Secrets 里的 OCI_CONFIG 没填或填错。")
        print(f"（原始错误：{e}）")
        sys.exit(EXIT_CONFIG)


def all_results(fn, *args, **kwargs):
    return oci.pagination.list_call_get_all_results(fn, *args, **kwargs).data


def find_existing_instance(compute, compartment_id, shape):
    try:
        instances = all_results(compute.list_instances, compartment_id)
    except ServiceError:
        return None
    for inst in instances:
        if inst.shape == shape and inst.lifecycle_state not in ("TERMINATED", "TERMINATING"):
            return inst
    return None


def find_public_subnet(vn, compartment_id):
    subnets = [s for s in all_results(vn.list_subnets, compartment_id)
               if s.lifecycle_state == "AVAILABLE"]
    if not subnets:
        return None
    for s in subnets:
        name = s.display_name or ""
        if "public" in name.lower() or "公共" in name:
            return s
    return subnets[0]


def find_ubuntu_image(compute, compartment_id, shape):
    images = all_results(
        compute.list_images,
        compartment_id,
        operating_system="Canonical Ubuntu",
        operating_system_version="24.04",
        shape=shape,
    )
    images = [i for i in images if i.lifecycle_state == "AVAILABLE"]
    if not images:
        return None
    images.sort(key=lambda i: i.time_created, reverse=True)
    return images[0]


def get_public_ip(compute, vn, compartment_id, instance_id):
    atts = all_results(compute.list_vnic_attachments, compartment_id, instance_id=instance_id)
    if not atts:
        return None
    vnic = vn.get_vnic(atts[0].vnic_id).data
    return vnic.public_ip


def wait_until_running(compute, vn, compartment_id, inst, marker):
    """等实例到 RUNNING 并打印成功标记。marker 为 SNATCH_RESULT 或 MICRO_RESULT。"""
    log(f"实例已创建：{inst.display_name}（{inst.lifecycle_state}），等待开机…")
    for _ in range(30):  # 最多等约 10 分钟
        cur = compute.get_instance(inst.id).data
        if cur.lifecycle_state == "RUNNING":
            ip = get_public_ip(compute, vn, compartment_id, cur.id)
            print(f"{marker}=SUCCESS ip={ip}")
            print(f"抢到了！公网 IP：{ip}")
            return True
        if cur.lifecycle_state in ("TERMINATED", "TERMINATING"):
            log("实例被终止了，本轮按未成功处理。")
            return False
        time.sleep(20)
    print(f"{marker}=SUCCESS ip=PENDING")
    print("实例已创建，但开机较慢；公网 IP 去 Oracle 控制台里看。")
    return True


def classify_error(e):
    """把 ServiceError 分成 capacity / limit / auth / other 四类。"""
    msg = (e.message or "")
    code = (e.code or "")
    if "out of host capacity" in msg.lower() or e.status == 429 or code == "TooManyRequests":
        return "capacity"
    if e.status in (401, 403):
        return "auth"
    if code in ("LimitExceeded", "QuotaExceeded") or "limit" in code.lower():
        return "limit"
    return "other"


def try_launch_micro(compute, vn, compartment_id, ad_name, subnet, state):
    """试一次小鸡。state['micro'] 取值：pending / done / blocked。"""
    if state["micro"] != "pending":
        return
    existing = find_existing_instance(compute, compartment_id, SHAPE_MICRO)
    if existing is not None:
        log(f"小鸡已存在（{existing.lifecycle_state}），不重复创建。")
        state["micro"] = "done"
        return
    image = find_ubuntu_image(compute, compartment_id, SHAPE_MICRO)
    if image is None:
        log("没找到小鸡用的 Ubuntu 24.04 x86 镜像，本轮跳过小鸡。")
        state["micro"] = "blocked"
        return
    details = LaunchInstanceDetails(
        compartment_id=compartment_id,
        availability_domain=ad_name,
        shape=SHAPE_MICRO,
        display_name=NAME_MICRO,
        create_vnic_details=CreateVnicDetails(
            subnet_id=subnet.id, assign_public_ip=True, display_name="e2-vnic"
        ),
        source_details=InstanceSourceViaImageDetails(image_id=image.id),
        metadata={"ssh_authorized_keys": SSH_PUBLIC_KEY},
    )
    try:
        resp = compute.launch_instance(details)
    except ServiceError as e:
        kind = classify_error(e)
        if kind == "capacity":
            log("小鸡暂时也没容量，下一轮再试（不影响抢 A1）。")
        elif kind == "limit":
            log("小鸡触及免费额度上限（多半是已有 2 台 Micro），本轮不再试小鸡。")
            state["micro"] = "blocked"
        elif kind == "auth":
            raise
        else:
            log(f"小鸡创建遇到其他错误 {e.status} {e.code}，本轮跳过小鸡。")
            state["micro"] = "blocked"
        return
    ok = wait_until_running(compute, vn, compartment_id, resp.data, "MICRO_RESULT")
    state["micro"] = "done" if ok else "pending"


def try_launch_a1(compute, vn, compartment_id, ad_name, subnet, image, ocpus, memory):
    """试一次 A1。返回 success / capacity / limit / auth / other。"""
    existing = find_existing_instance(compute, compartment_id, SHAPE_A1)
    if existing is not None:
        log(f"发现已有 A1 实例（{existing.lifecycle_state}），不重复创建。")
        ok = wait_until_running(compute, vn, compartment_id, existing, "SNATCH_RESULT")
        return "success" if ok else "capacity"
    details = LaunchInstanceDetails(
        compartment_id=compartment_id,
        availability_domain=ad_name,
        shape=SHAPE_A1,
        display_name=NAME_A1,
        shape_config=LaunchInstanceShapeConfigDetails(ocpus=ocpus, memory_in_gbs=memory),
        create_vnic_details=CreateVnicDetails(
            subnet_id=subnet.id, assign_public_ip=True, display_name="a1-vnic"
        ),
        source_details=InstanceSourceViaImageDetails(image_id=image.id),
        metadata={"ssh_authorized_keys": SSH_PUBLIC_KEY},
    )
    try:
        resp = compute.launch_instance(details)
    except ServiceError as e:
        return classify_error(e)
    ok = wait_until_running(compute, vn, compartment_id, resp.data, "SNATCH_RESULT")
    return "success" if ok else "capacity"


def main():
    ocpus = float(os.environ.get("OCI_OCPUS") or 1)
    memory = float(os.environ.get("OCI_MEMORY_GB") or 6)
    loop_minutes = float(os.environ.get("SNATCH_LOOP_MINUTES") or 0)
    want_micro = (os.environ.get("SNATCH_MICRO") or "1") != "0"

    config = load_config()
    compartment_id = config["tenancy"]
    compute = ComputeClient(config)
    vn = VirtualNetworkClient(config)
    identity = IdentityClient(config)

    try:
        ads = all_results(identity.list_availability_domains, compartment_id)
        subnet = find_public_subnet(vn, compartment_id)
        image_a1 = find_ubuntu_image(compute, compartment_id, SHAPE_A1)
    except ServiceError as e:
        print(f"准备阶段被 API 拒绝（{e.status} {e.code}）：{e.message}")
        print("多半是认证信息不对：检查 Secrets 里 OCI_CONFIG / OCI_PRIVATE_KEY 是否完整粘贴。")
        sys.exit(EXIT_ERROR)

    if subnet is None:
        print("没找到可用子网：去控制台确认 Van-main 及其公共子网还在。")
        sys.exit(EXIT_ERROR)
    if image_a1 is None:
        print("没找到 Ubuntu 24.04 的 ARM 镜像。")
        sys.exit(EXIT_ERROR)

    ad_name = ads[0].name
    log(f"可用域 {ad_name}｜子网 {subnet.display_name}｜镜像 {image_a1.display_name}")
    log(f"目标：{SHAPE_A1}，{ocpus:g} OCPU / {memory:g} GB"
        + (f"；循环模式 {loop_minutes:g} 分钟" if loop_minutes > 0 else "；单次尝试")
        + ("；顺带抢小鸡" if want_micro else ""))

    state = {"micro": "pending" if want_micro else "blocked"}
    deadline = time.time() + loop_minutes * 60
    attempt = 0

    while True:
        attempt += 1
        # 先抢小鸡：基本常年有货，通常第一轮就到手，之后自动跳过
        try:
            try_launch_micro(compute, vn, compartment_id, ad_name, subnet, state)
        except ServiceError as e:
            print(f"认证/权限错误（{e.status} {e.code}）：{e.message}")
            print("检查 Secrets 里 OCI_CONFIG / OCI_PRIVATE_KEY 是否完整、是否同一对密钥。")
            sys.exit(EXIT_ERROR)

        result = try_launch_a1(compute, vn, compartment_id, ad_name, subnet,
                               image_a1, ocpus, memory)
        if result == "success":
            sys.exit(EXIT_OK)
        if result == "auth":
            print("A1 创建被拒：认证/权限错误，检查 Secrets 里的配置和私钥。")
            sys.exit(EXIT_ERROR)
        if result == "limit":
            print("触及 A1 免费额度上限：多半已有一台 A1 实例占满额度，去控制台确认。")
            sys.exit(EXIT_ERROR)
        if result == "other":
            print("A1 创建遇到未分类错误，下一轮运行再试。")
            sys.exit(EXIT_ERROR)

        # capacity：容量不足或限流
        print("SNATCH_RESULT=CAPACITY")
        if loop_minutes <= 0 or time.time() >= deadline:
            log(f"本轮共尝试 {attempt} 次，未抢到，等下一次运行。")
            sys.exit(EXIT_CAPACITY)
        wait_s = random.uniform(45, 75)
        log(f"第 {attempt} 次未抢到，{wait_s:.0f} 秒后重试…")
        time.sleep(min(wait_s, max(0, deadline - time.time())))


if __name__ == "__main__":
    main()
