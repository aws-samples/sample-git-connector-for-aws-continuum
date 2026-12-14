"""Send notifications to SNS and an optional IM webhook (WeCom / DingTalk / Feishu)."""
import json
import os
import urllib.request


def _webhook_body(kind, text):
    if kind in ("wecom", "dingtalk"):
        return {"msgtype": "text", "text": {"content": text}}
    if kind == "feishu":
        return {"msg_type": "text", "content": {"text": text}}
    return None


def send(subject, text, webhook=None, sns=None):
    topic = os.environ.get("TOPIC_ARN")
    if sns is not None and topic:
        try:
            sns.publish(TopicArn=topic, Subject=subject[:99], Message=text)
        except Exception as e:  # never fail the run because of notification
            print(f"WARN: SNS publish failed: {e}")
    webhook = webhook or {}
    body = _webhook_body(webhook.get("type", "none"), f"{subject}\n{text}")
    if body and webhook.get("url"):
        try:
            req = urllib.request.Request(webhook["url"], data=json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json"}, method="POST")
            urllib.request.urlopen(req, timeout=10).read()  # noqa: S310
        except Exception as e:
            print(f"WARN: webhook failed: {e}")
