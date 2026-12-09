# -*- coding: utf-8 -*-
"""
教育部教育考试院网上培训平台（kwstudy.neea.edu.cn）自动学习脚本

工作流程：
    1. 使用 Cookie 建立会话（Cookie 失效时从浏览器重新复制）
    2. /Staff 页面解析 trainingTimeSID（培训场次）
    3. /Staff/GetStaffCourseProgressList 取课程与进度
    4. 对每门未完成课程：打开 /Staff/ShowVideo 取页面令牌，
       依次调用 UpdateTimeLengthForOnPlay -> UpdateBySID -> UpdateTimeLengthForOnPause
    5. 复核进度并输出统计

用法：
    python neea_study.py            # 只刷必修课（默认分片上报）
    python neea_study.py --all      # 必修 + 选修
    python neea_study.py --single   # 单片直报，速度最快
"""
import argparse
import html
import os
import re
import sys
import time
from datetime import datetime

import requests

# ----------------------------- 配置区 -----------------------------

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
BASE = "https://kwstudy.neea.edu.cn"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/132.0.0.0 Safari/537.36")

# Cookie 优先从同目录 cookie.txt 读取；也可直接写在这里
COOKIE = ""

SLICE_COUNT = 5        # 分片模式下每门课的上报次数
SLICE_INTERVAL = 1.0   # 分片模式下每次上报的间隔（秒）
REQUEST_TIMEOUT = 30

# --------------------------- 基础设施 -----------------------------


def log(msg, indent=0):
    print("%s[%s] %s" % (" " * indent, datetime.now().strftime("%H:%M:%S"), msg), flush=True)


def mmss(sec):
    sec = int(sec)
    return "%02d:%02d" % (sec // 60, sec % 60)


def mins(sec):
    return round(sec / 60.0, 1)


class Platform:
    def __init__(self, cookie):
        self.s = requests.Session()
        self.s.headers.update({
            "User-Agent": UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9",
            "Cookie": cookie.strip(),
        })

    def _check(self, r, tag):
        if r.status_code != 200:
            raise RuntimeError("%s 请求失败 HTTP %s" % (tag, r.status_code))
        return r

    def _req(self, method, url, retries=4, **kw):
        """带重试的请求：站点偶发 TLS EOF，重试可恢复"""
        kw.setdefault("timeout", REQUEST_TIMEOUT)
        last = None
        for i in range(retries):
            try:
                r = self.s.request(method, url, **kw)
                if r.status_code >= 500:
                    raise RuntimeError("HTTP %s" % r.status_code)
                return r
            except (requests.exceptions.SSLError, requests.exceptions.ConnectionError,
                    requests.exceptions.Timeout) as e:
                last = e
                time.sleep(1.2 * (i + 1))
        raise RuntimeError("网络请求失败（已重试 %d 次）：%s" % (retries, last))

    # ---------------- 场次 ----------------
    def training_time_sid(self):
        r = self._check(self._req("GET", BASE + "/Staff"), "学员首页")
        if "onTraining(" not in r.text:
            raise RuntimeError("Cookie 已失效或未登录：页面中未发现培训入口")
        sids = re.findall(r"onTraining\('([0-9A-Fa-f]{16,})'\)", r.text)
        if not sids:
            raise RuntimeError("未解析到 trainingTimeSID")
        return sids[0]

    # ---------------- 培训主体 ID ----------------
    def training_sid(self, training_time_sid):
        url = "%s/Staff/DetailsTraining?trainingTimeSID=%s" % (BASE, training_time_sid)
        r = self._check(self._req("GET", url), "培训详情页")
        m = re.search(r"trainingSID = '([0-9A-Fa-f]{16,})'", r.text)
        if not m:
            raise RuntimeError("未解析到 trainingSID")
        name = re.search(r"培训是：\s*<span[^>]*>([^<]+)</span>", r.text)
        self.training_name = html.unescape(name.group(1)).strip() if name else "培训项目"
        return m.group(1)

    def is_all_finished(self, training_sid):
        url = "%s/Staff/GetIsCourseFinishedByStaffSIDAndTrainingSID?trainingSID=%s" % (BASE, training_sid)
        r = self._check(self._req("GET", url, headers={
            "Referer": "%s/Staff/DetailStaffProgress?trainingSID=%s" % (BASE, training_sid)}), "完成状态")
        return r.text.strip().lower() == "true"

    # ---------------- 课程列表 ----------------
    def courses(self, training_sid, course_type):
        r = self._req(
            "POST", BASE + "/Staff/GetStaffCourseProgressList",
            headers={
                "Referer": "%s/Staff/DetailStaffProgress?trainingSID=%s" % (BASE, training_sid),
                "X-Requested-With": "XMLHttpRequest",
                "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                "Origin": BASE,
            },
            data={"progressState": "", "courseType": str(course_type), "trainingSID": training_sid},
        )
        self._check(r, "课程列表")
        return r.json()

    # ---------------- 播放页（取页面令牌） ----------------
    def open_video(self, training_sid, staff_course_sid):
        url = "%s/Staff/ShowVideo?staffCourseProgressSID=%s&gongingTrainingSID=%s" % (
            BASE, staff_course_sid, training_sid)
        r = self._check(self._req("GET", url), "播放页")
        m = re.search(r'id="inputToken" value="([^"]+)"', r.text)
        if not m:
            raise RuntimeError("播放页未找到令牌 inputToken")
        token = m.group(1)
        headers = {
            "Referer": url,
            "X-Requested-With": "XMLHttpRequest",
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            "Origin": BASE,
            "RequestVerificationToken": token,
        }
        return url, headers

    def _post(self, path, url, headers, data):
        r = self._req("POST", BASE + path, headers=headers, data=data)
        self._check(r, path)
        try:
            return r.json()
        except ValueError:
            raise RuntimeError("%s 返回非 JSON：%s" % (path, r.text[:120]))

    def play_start(self, url, headers, sid):
        return self._post("/Staff/UpdateTimeLengthForOnPlay", url, headers, {"SID": sid})

    def play_stop(self, url, headers, sid):
        return self._post("/Staff/UpdateTimeLengthForOnPause", url, headers, {"SID": sid})

    def report(self, url, headers, sid, seconds):
        """上报观看进度（服务端按该值覆盖课程进度）"""
        return self._post("/Staff/UpdateBySID", url, headers,
                          {"SID": sid, "ProgressTimeLength": int(seconds)})


# ---------------------------- 学习逻辑 ----------------------------


def study_one(pf, training_sid, item, sliced):
    name = item["CourseName"]
    sid = item["SID"]
    total_sec = int(item["CourseTimeLength"])
    cur_sec = int(item["ProgressTimeLength"])

    log("【%s】【%s】 [1/1] 考核要求：%.1f分钟  已完成：%.1f分钟"
        "（%.1f%%，服务端课程进度 %.1f%%）"
        % (pf.training_name, name, mins(total_sec), mins(cur_sec),
           cur_sec * 100.0 / total_sec, cur_sec * 100.0 / total_sec))
    log("	视频 [1/1] 全一集　%s　当前进度 %d%%" % (mmss(total_sec), int(cur_sec * 100 / total_sec)), indent=4)

    if cur_sec >= total_sec:
        log("[OK]   进度已满，补一次上报以触发结课", indent=4)
        url, headers = pf.open_video(training_sid, sid)
        pf.play_start(url, headers, sid)
        _confirm_finish(pf, url, headers, sid, total_sec)
        pf.play_stop(url, headers, sid)
        return 0

    url, headers = pf.open_video(training_sid, sid)
    pf.play_start(url, headers, sid)

    if sliced:
        points = [int(total_sec * (i + 1) / SLICE_COUNT) for i in range(SLICE_COUNT)]
        for p in points:
            if p <= cur_sec:
                continue
            res = pf.report(url, headers, sid, p)
            if res.get("ExceuteResultType") != 1:
                log("[ERR]  进度上报失败：%s" % res.get("Message"), indent=4)
                return 0
            if p < total_sec:
                log("	   已上报进度 %.1f%%" % (p * 100.0 / total_sec), indent=4)
                time.sleep(SLICE_INTERVAL)
    else:
        res = pf.report(url, headers, sid, total_sec)
        if res.get("ExceuteResultType") != 1:
            log("[ERR]  进度上报失败：%s" % res.get("Message"), indent=4)
            return 0

    ok = _confirm_finish(pf, url, headers, sid, total_sec)
    pf.play_stop(url, headers, sid)
    delta = (total_sec - cur_sec) / 60.0
    log("[OK]       视频完成，进度 100%%（本次 +%.1f 分钟）" % delta, indent=4)
    if ok:
        log("[OK]   课程达标（%.1f 分钟），自动跳转下一门课程" % mins(total_sec), indent=4)
    else:
        log("[WARN] 进度已满但结课状态未更新，可稍后重跑本脚本补齐", indent=4)
    return total_sec - cur_sec


def _confirm_finish(pf, url, headers, sid, total_sec, tries=3):
    """服务端需两次上报才会把状态由「学习中」置为「已学完」，这里补齐"""
    for i in range(tries):
        res = pf.report(url, headers, sid, total_sec)
        if res.get("Result") == 2:
            return True
        time.sleep(1.0 + i)
    return False


def run(args):
    cookie = COOKIE
    ck_path = os.path.join(SCRIPT_DIR, "cookie.txt")
    if os.path.exists(ck_path):
        cookie = open(ck_path, encoding="utf-8").read().strip()
    if not cookie:
        sys.exit("未配置 Cookie：请写入 cookie.txt 或脚本顶部 COOKIE")

    pf = Platform(cookie)
    gonging_sid = pf.training_time_sid()
    training_sid = pf.training_sid(gonging_sid)
    log("培训场次 trainingTimeSID=%s / trainingSID=%s" % (gonging_sid, training_sid))

    types = [1, 2] if args.all else [1]
    total_gain = 0

    for ctype in types:
        data = pf.courses(training_sid, ctype)
        items = data.get("staffCourseProgressList") or []
        if not items:
            continue
        label = "必修" if ctype == 1 else "选修"
        req = int(data.get("CourseTotalTimeLength") or 0)
        done = sum(int(i["ProgressTimeLength"]) for i in items)
        log("【课程学习·%s】[%d门] 考核要求：%.1f分钟 已完成：%.1f分钟（%.1f%%）"
            % (label, len(items), mins(req), mins(done), done * 100.0 / req if req else 0))

        pending = [i for i in items if i["Status"] != 2]
        for item in pending:
            total_gain += study_one(pf, training_sid, item, args.sliced)
            time.sleep(0.3)

    # 复核
    data = pf.courses(training_sid, 1)
    items = data.get("staffCourseProgressList") or []
    done = sum(int(i["ProgressTimeLength"]) for i in items)
    req = int(data.get("CourseTotalTimeLength") or 0)
    finished = sum(1 for i in items if i["Status"] == 2)
    log("-" * 62)
    log("复核结果：必修 %d 门，已达标 %d 门；累计 %.1f / %.1f 分钟（%.1f%%）"
        % (len(items), finished, mins(done), mins(req), done * 100.0 / req if req else 0))
    log("本次新增学习时长：%.1f 分钟" % (total_gain / 60.0))
    log("培训整体完成状态：%s" % ("已达成，可进入考试" if pf.is_all_finished(training_sid)
                                else "未达成，请检查是否需继续学习选修课程"))
    log("提示：学习达标后，请自行到考试入口完成考试环节。")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--all", action="store_true", help="同时学习选修课")
    ap.add_argument("--single", dest="sliced", action="store_false",
                    help="单片直报（最快，默认分片上报）")
    ap.set_defaults(sliced=True)
    run(ap.parse_args())
