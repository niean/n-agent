#!/usr/bin/env bash
# E2E 报告目录标识生成器：UTC+8 时间戳（精确到秒）+ 6 位随机十六进制后缀，
# 同秒并发不冲突。所有 E2E 报告目录命名统一走本脚本，禁止各脚本自造格式。
printf '%s-%s\n' "$(TZ=Asia/Shanghai date +%Y%m%d-%H%M%S)" \
  "$(od -An -N3 -tx1 /dev/urandom | tr -d ' \n')"
