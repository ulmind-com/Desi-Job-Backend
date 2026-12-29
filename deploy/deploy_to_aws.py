#!/usr/bin/env python3
"""Automated AWS EC2 provisioning & deployment script for Desi-Job-Backend.

Supports TWO modes cleanly (with zero secrets in git):
  1) Deploy directly to a user-created EC2 instance:
       python3 deploy/deploy_to_aws.py --host <EC2_PUBLIC_IP> --key-path /path/to/key.pem [--domain api.hireadesi.com]
  2) Auto-provision a brand new EC2 instance using IAM env vars (`AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`) & deploy:
       python3 deploy/deploy_to_aws.py [--instance-type t3.micro] [--domain api.hireadesi.com]
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path


BACKEND_ROOT = Path(__file__).resolve().parent.parent
BOOTSTRAP_SCRIPT = BACKEND_ROOT / "deploy" / "aws-ec2" / "bootstrap_ec2.sh"
SYSTEMD_UNIT = BACKEND_ROOT / "deploy" / "aws-ec2" / "desijobs-backend.service"
CANONICAL_OWNER_ID = "099720109477"  # Canonical official Ubuntu AMIs


def _require_boto3():
    try:
        import boto3  # type: ignore
        return boto3
    except ImportError:
        print("ERROR: boto3 is not installed. Run: .venv/bin/pip install boto3", file=sys.stderr)
        sys.exit(1)


def _ssh_opts(key_path: Path) -> list[str]:
    return [
        "-i", str(key_path),
        "-o", "StrictHostKeyChecking=no",
        "-o", "UserKnownHostsFile=/dev/null",
        "-o", "ConnectTimeout=10",
    ]


def _run_ssh(ip: str, ssh_user: str, key_path: Path, cmd: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["ssh", *_ssh_opts(key_path), f"{ssh_user}@{ip}", cmd],
        check=check,
        text=True,
    )


def _ensure_key_pair(ec2, key_name: str, key_path: Path) -> None:
    existing = ec2.describe_key_pairs(
        Filters=[{"Name": "key-name", "Values": [key_name]}]
    ).get("KeyPairs", [])
    if existing and key_path.exists():
        os.chmod(key_path, 0o600)
        print(f"Reusing existing EC2 key pair '{key_name}' -> {key_path}")
        return
    if existing and not key_path.exists():
        raise RuntimeError(
            f"EC2 key pair '{key_name}' already exists in AWS, but {key_path} is missing locally. "
            f"Pass --key-name with a fresh name or restore {key_path}."
        )
    key_path.parent.mkdir(parents=True, exist_ok=True)
    resp = ec2.create_key_pair(KeyName=key_name, KeyType="ed25519")
    key_path.write_text(resp["KeyMaterial"], encoding="utf-8")
    os.chmod(key_path, 0o600)
    print(f"Created EC2 key pair '{key_name}' -> {key_path}")


def _ensure_security_group(ec2, sg_name: str) -> str:
    sgs = ec2.describe_security_groups(
        Filters=[{"Name": "group-name", "Values": [sg_name]}]
    ).get("SecurityGroups", [])
    if sgs:
        sg_id = sgs[0]["GroupId"]
        print(f"Reusing security group '{sg_name}' ({sg_id})")
        return sg_id

    vpcs = ec2.describe_vpcs(Filters=[{"Name": "isDefault", "Values": ["true"]}]).get("Vpcs", [])
    if not vpcs:
        vpcs = ec2.describe_vpcs().get("Vpcs", [])
    if not vpcs:
        raise RuntimeError("No VPC found in target AWS region.")
    vpc_id = vpcs[0]["VpcId"]

    sg = ec2.create_security_group(
        GroupName=sg_name,
        Description="Desi Jobs Backend HTTP/HTTPS/SSH access",
        VpcId=vpc_id,
    )
    sg_id = sg["GroupId"]
    ec2.authorize_security_group_ingress(
        GroupId=sg_id,
        IpPermissions=[
            {"IpProtocol": "tcp", "FromPort": 22, "ToPort": 22, "IpRanges": [{"CidrIp": "0.0.0.0/0", "Description": "SSH"}]},
            {"IpProtocol": "tcp", "FromPort": 80, "ToPort": 80, "IpRanges": [{"CidrIp": "0.0.0.0/0", "Description": "HTTP"}]},
            {"IpProtocol": "tcp", "FromPort": 443, "ToPort": 443, "IpRanges": [{"CidrIp": "0.0.0.0/0", "Description": "HTTPS"}]},
        ],
    )
    print(f"Created security group '{sg_name}' ({sg_id})")
    return sg_id


def _find_ubuntu_ami(ec2) -> str:
    images = ec2.describe_images(
        Owners=[CANONICAL_OWNER_ID],
        Filters=[
            {"Name": "name", "Values": ["ubuntu/images/hvm-ssd-gp3/ubuntu-noble-24.04-amd64-server-*"]},
            {"Name": "state", "Values": ["available"]},
        ],
    ).get("Images", [])
    if not images:
        raise RuntimeError("Could not locate Ubuntu 24.04 LTS AMI.")
    images.sort(key=lambda img: img.get("CreationDate", ""), reverse=True)
    return images[0]["ImageId"]


def _ensure_instance(ec2, name_tag: str, instance_type: str, key_name: str, sg_id: str) -> str:
    reservations = ec2.describe_instances(
        Filters=[
            {"Name": "tag:Name", "Values": [name_tag]},
            {"Name": "instance-state-name", "Values": ["pending", "running", "stopping", "stopped"]},
        ]
    ).get("Reservations", [])
    for res in reservations:
        for inst in res.get("Instances", []):
            inst_id = inst["InstanceId"]
            state = inst["State"]["Name"]
            if state == "stopped":
                ec2.start_instances(InstanceIds=[inst_id])
            print(f"Reusing EC2 instance '{name_tag}' ({inst_id}, state={state})")
            ec2.get_waiter("instance_running").wait(InstanceIds=[inst_id])
            return inst_id

    ami_id = _find_ubuntu_ami(ec2)
    run = ec2.run_instances(
        ImageId=ami_id,
        InstanceType=instance_type,
        KeyName=key_name,
        SecurityGroupIds=[sg_id],
        MinCount=1,
        MaxCount=1,
        BlockDeviceMappings=[
            {
                "DeviceName": "/dev/sda1",
                "Ebs": {"VolumeSize": 20, "VolumeType": "gp3", "DeleteOnTermination": True},
            }
        ],
        TagSpecifications=[
            {
                "ResourceType": "instance",
                "Tags": [{"Key": "Name", "Value": name_tag}, {"Key": "Project", "Value": "DesiJobs"}],
            }
        ],
    )
    inst_id = run["Instances"][0]["InstanceId"]
    print(f"Launched EC2 instance '{name_tag}' ({inst_id}, type={instance_type}, ami={ami_id})")
    ec2.get_waiter("instance_running").wait(InstanceIds=[inst_id])
    return inst_id


def _ensure_elastic_ip(ec2, inst_id: str, eip_tag: str) -> str:
    addrs = ec2.describe_addresses(
        Filters=[{"Name": "tag:Name", "Values": [eip_tag]}]
    ).get("Addresses", [])
    if addrs:
        alloc_id = addrs[0]["AllocationId"]
        public_ip = addrs[0]["PublicIp"]
        if addrs[0].get("InstanceId") != inst_id:
            ec2.associate_address(AllocationId=alloc_id, InstanceId=inst_id, AllowReassociation=True)
        print(f"Reusing Elastic IP {public_ip} ({alloc_id})")
        return public_ip

    alloc = ec2.allocate_address(Domain="vpc")
    alloc_id = alloc["AllocationId"]
    public_ip = alloc["PublicIp"]
    ec2.create_tags(
        Resources=[alloc_id],
        Tags=[{"Key": "Name", "Value": eip_tag}, {"Key": "Project", "Value": "DesiJobs"}],
    )
    ec2.associate_address(AllocationId=alloc_id, InstanceId=inst_id)
    print(f"Allocated & associated Elastic IP {public_ip} ({alloc_id})")
    return public_ip


def _detect_ssh_user(ip: str, key_path: Path, candidates: list[str], timeout_s: int = 180) -> str:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        for user in candidates:
            res = subprocess.run(
                ["ssh", *_ssh_opts(key_path), f"{user}@{ip}", "echo ready"],
                capture_output=True,
                text=True,
            )
            if res.returncode == 0:
                return user
        time.sleep(5)
    raise TimeoutError(f"Timed out waiting for SSH on {ip} as {candidates}")


def _build_caddyfile(domains: list[str], cloudflare_proxied: bool) -> str:
    site_block = ", ".join(domains)
    tls_line = "    tls internal\n" if cloudflare_proxied else ""
    return (
        f"{site_block} {{\n"
        f"{tls_line}"
        "    encode zstd gzip\n"
        "    reverse_proxy 127.0.0.1:8000 {\n"
        "        header_up Host {host}\n"
        "        header_up X-Real-IP {remote_host}\n"
        "        header_up X-Forwarded-Proto {scheme}\n"
        "    }\n"
        "}\n"
    )


def _render_systemd_unit(ssh_user: str) -> str:
    raw = SYSTEMD_UNIT.read_text(encoding="utf-8")
    return raw.replace("User=ubuntu", f"User={ssh_user}").replace("Group=ubuntu", f"Group={ssh_user}")


def _deploy_code(ip: str, ssh_user: str, key_path: Path, domains: list[str], cloudflare_proxied: bool) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        bundle = tmp_dir / "backend.tar.gz"
        caddyfile = tmp_dir / "Caddyfile"
        unitfile = tmp_dir / "desijobs-backend.service"
        caddyfile.write_text(_build_caddyfile(domains, cloudflare_proxied), encoding="utf-8")
        unitfile.write_text(_render_systemd_unit(ssh_user), encoding="utf-8")

        subprocess.run(
            [
                "tar",
                "--exclude=.git",
                "--exclude=.venv",
                "--exclude=__pycache__",
                "--exclude=*.pyc",
                "-czf",
                str(bundle),
                "-C",
                str(BACKEND_ROOT),
                ".",
            ],
            check=True,
        )

        scp_base = ["scp", *_ssh_opts(key_path)]
        subprocess.run([*scp_base, str(BOOTSTRAP_SCRIPT), f"{ssh_user}@{ip}:/tmp/bootstrap_ec2.sh"], check=True)
        subprocess.run([*scp_base, str(unitfile), f"{ssh_user}@{ip}:/tmp/desijobs-backend.service"], check=True)
        subprocess.run([*scp_base, str(caddyfile), f"{ssh_user}@{ip}:/tmp/Caddyfile"], check=True)
        subprocess.run([*scp_base, str(bundle), f"{ssh_user}@{ip}:/tmp/backend.tar.gz"], check=True)

    remote_cmd = (
        f"sudo bash /tmp/bootstrap_ec2.sh {ssh_user} && "
        "tar -xzf /tmp/backend.tar.gz -C /opt/desi-jobs-backend && "
        "if [ ! -d /opt/desi-jobs-backend/.venv ]; then "
        "  python3 -m venv /opt/desi-jobs-backend/.venv; "
        "fi && "
        "/opt/desi-jobs-backend/.venv/bin/pip install --upgrade pip && "
        "/opt/desi-jobs-backend/.venv/bin/pip install -r /opt/desi-jobs-backend/requirements.txt && "
        "sudo mv /tmp/desijobs-backend.service /etc/systemd/system/desijobs-backend.service && "
        "sudo mv /tmp/Caddyfile /etc/caddy/Caddyfile && "
        "sudo systemctl daemon-reload && "
        "sudo systemctl enable --now desijobs-backend && "
        "sudo systemctl restart desijobs-backend && "
        "sudo systemctl enable --now caddy && "
        "(sudo systemctl reload caddy || sudo systemctl restart caddy)"
    )
    _run_ssh(ip, ssh_user, key_path, remote_cmd)
    _run_ssh(ip, ssh_user, key_path, "sleep 3 && curl -fsS http://127.0.0.1:8000/health && echo ''")


def main() -> int:
    parser = argparse.ArgumentParser(description="Provision & deploy Desi-Job-Backend to AWS EC2")
    parser.add_argument("--host", default="", help="Existing EC2 Public IP/hostname (skips boto3 provisioning)")
    parser.add_argument("--user", default="", help="SSH user (auto-detects ubuntu or ec2-user when omitted)")
    parser.add_argument("--region", default=os.getenv("AWS_REGION") or os.getenv("AWS_DEFAULT_REGION") or "us-east-1")
    parser.add_argument("--instance-type", default="t3.small")
    parser.add_argument("--name", default="desi-jobs-backend-prod")
    parser.add_argument("--key-name", default="desi-jobs-backend-key")
    parser.add_argument("--key-path", default=str(Path.home() / ".ssh" / "desi-jobs-backend-key.pem"))
    parser.add_argument("--domain", default="", help="Optional custom HTTPS domain e.g. api.hireadesi.com")
    parser.add_argument("--cloudflare-proxied", action="store_true", help="Use internal TLS if behind Cloudflare Full SSL")
    parser.add_argument("--skip-code-deploy", action="store_true")
    args = parser.parse_args()

    key_path = Path(args.key_path).expanduser()
    inst_id = "manual-ec2"

    if args.host.strip():
        public_ip = args.host.strip()
        if not key_path.exists():
            print(f"ERROR: SSH key file not found at {key_path}", file=sys.stderr)
            return 1
        os.chmod(key_path, 0o600)
    else:
        boto3 = _require_boto3()
        sts = boto3.client("sts", region_name=args.region)
        ident = sts.get_caller_identity()
        print(f"Authenticated AWS Account: {ident['Account']} ARN: {ident['Arn']} Region: {args.region}")

        ec2 = boto3.client("ec2", region_name=args.region)
        _ensure_key_pair(ec2, args.key_name, key_path)
        sg_id = _ensure_security_group(ec2, "desi-jobs-backend-sg")
        inst_id = _ensure_instance(ec2, args.name, args.instance_type, args.key_name, sg_id)
        public_ip = _ensure_elastic_ip(ec2, inst_id, f"{args.name}-eip")

    sslip_domain = f"{public_ip.replace('.', '-')}.sslip.io"
    domains = [d for d in [args.domain.strip(), sslip_domain] if d]

    if not args.skip_code_deploy:
        candidates = [args.user.strip()] if args.user.strip() else ["ubuntu", "ec2-user"]
        print(f"Connecting via SSH to {public_ip} ...")
        ssh_user = _detect_ssh_user(public_ip, key_path, candidates)
        print(f"SSH connected as '{ssh_user}'")
        _deploy_code(public_ip, ssh_user, key_path, domains, args.cloudflare_proxied)

    print("\n=== AWS DEPLOYMENT READY ===")
    print(f"Instance ID : {inst_id}")
    print(f"Public IP   : {public_ip}")
    print(f"HTTPS URL   : https://{domains[0]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
