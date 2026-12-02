"""Retired local integration helper; B/C services are deployed independently."""
if __name__ == "__main__":
    raise SystemExit("正式HTTP接入不再由A启动或修改B/C。请按B/C的README独立启动对应服务；A只需配置UNIPULSE_BASE_URL。")
