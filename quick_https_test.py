#!/usr/bin/env python3
"""
Quick HTTPS Proxy Test
Automated testing of HTTPS proxy functionality

MIT License
Copyright (c) 2025 Anju982
Licensed under the MIT License. See LICENSE file for details.
"""

import urllib.request
import urllib.error
import socket
import sys
import time


def proxy_port_open(port: int = 8080, host: str = "localhost") -> bool:
    """True when something is accepting connections on the proxy port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(1.0)
        try:
            sock.connect((host, port))
            return True
        except OSError:
            return False


def test_url(url, description):
    """Test a single URL through the proxy"""
    proxy_url = f"http://localhost:8080/{url}"
    
    print(f"\n🧪 {description}")
    print(f"   URL: {proxy_url}")
    
    try:
        start_time = time.time()
        
        with urllib.request.urlopen(proxy_url, timeout=10) as response:
            duration = time.time() - start_time
            content = response.read()
            
            print(f"   ✅ SUCCESS")
            print(f"      Status: {response.status}")
            print(f"      Time: {duration:.2f}s")
            print(f"      Size: {len(content)} bytes")
            
            # Show preview of content
            preview = content.decode('utf-8', errors='ignore')[:100]
            print(f"      Preview: {preview}...")
            
            return True
            
    except Exception as e:
        duration = time.time() - start_time
        print(f"   ❌ FAILED")
        print(f"      Error: {str(e)}")
        print(f"      Time: {duration:.2f}s")
        
        return False

def main():
    """Run all tests"""
    print("🚀 Quick HTTPS Proxy Test Suite")
    print("=" * 50)

    if not proxy_port_open():
        print("❌ Nothing is listening on port 8080 - start the proxy first:")
        print("   python working_https_proxy.py")
        return 1
    
    tests = [
        ("https://httpbin.org/ip", "HTTPS IP Check"),
        ("https://www.example.com", "HTTPS Example.com"),
        ("https://jsonplaceholder.typicode.com/posts/1", "HTTPS JSON API"),
        ("http://httpbin.org/user-agent", "HTTP User Agent"),
        ("google.com", "Auto-HTTPS Detection"),
    ]
    
    passed = 0
    total = len(tests)
    
    for url, description in tests:
        if test_url(url, description):
            passed += 1
        time.sleep(1)  # Brief delay between tests
    
    print(f"\n📊 Test Results:")
    print(f"   Passed: {passed}/{total}")
    print(f"   Success Rate: {(passed/total)*100:.1f}%")
    
    if passed == total:
        print("   🎉 All tests passed! HTTPS proxy is working perfectly!")
        return 0
    elif passed > 0:
        print("   🔶 Some tests passed. Check failing tests above.")
        return 1
    else:
        print("   ❌ All tests failed. Check if proxy server is running.")
        return 1

if __name__ == "__main__":
    sys.exit(main())
