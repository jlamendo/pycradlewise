/*
 * Frida hook — dump the Cradlewise AWS IoT device cert + private key (no root needed).
 *
 * The app stores its IoT mTLS cert in a BouncyCastle keystore and loads it via the AWS
 * SDK's AWSIotKeystoreHelper.getIotKeystore(certId, path, keystoreName, password). We hook
 * that, and from the returned KeyStore export the client certificate (PEM) and the RSA
 * private key (PKCS#8 PEM). These are exactly what pycradlewise needs for the MQTT/Janus
 * connection.
 *
 * Usage (on l1, the phone host) — uses the ble_tools/frida_setup gadget flow:
 *   1. Patch + install the app with the Frida gadget (ble_tools/frida_setup 01–05),
 *      OR use a frida-server if you have one.
 *   2. Launch the app and OPEN THE LIVE VIDEO (or let it connect) so loadKeyStore runs.
 *   3. Attach:  frida -U -n "Cradlewise" -l frida_dump_cert.js     (or -f to spawn)
 *   4. Copy the blocks between the ===…BEGIN/END=== markers into cert.pem and key.pem.
 *      Move both to z2; then pycradlewise connects via CradlewiseVideoStreamClient.from_cert_files().
 */
Java.perform(function () {
  function toPem(der, label) {
    var b64 = Java.use("android.util.Base64").encodeToString(der, 0); // 0 = DEFAULT (line-wrapped)
    return "-----BEGIN " + label + "-----\n" + b64.trim() + "\n-----END " + label + "-----";
  }

  function dumpKeystore(ks, alias, pwd) {
    try {
      var cert = ks.getCertificate(alias);
      if (cert) {
        console.log("\n===CRADLEWISE_CERT_BEGIN===");
        console.log(toPem(cert.getEncoded(), "CERTIFICATE"));
        console.log("===CRADLEWISE_CERT_END===");
      }
      var pwdChars = Java.use("java.lang.String").$new(pwd).toCharArray();
      var key = ks.getKey(alias, pwdChars);
      if (key) {
        console.log("===CRADLEWISE_KEY_BEGIN===");           // getEncoded() = PKCS#8 DER
        console.log(toPem(key.getEncoded(), "PRIVATE KEY"));
        console.log("===CRADLEWISE_KEY_END===\n");
      }
    } catch (e) {
      console.log("[!] dumpKeystore error: " + e);
    }
  }

  // Primary hook: AWS SDK keystore loader (gives us the KeyStore + password directly).
  try {
    var H = Java.use("com.amazonaws.mobileconnectors.iot.AWSIotKeystoreHelper");
    H.getIotKeystore.overload(
      "java.lang.String", "java.lang.String", "java.lang.String", "java.lang.String"
    ).implementation = function (certId, path, name, pwd) {
      var ks = this.getIotKeystore(certId, path, name, pwd);
      console.log("[+] getIotKeystore(certId=" + certId + ", name=" + name + ")");
      if (ks) dumpKeystore(ks, certId, pwd);
      return ks;
    };
    console.log("[+] Hooked AWSIotKeystoreHelper.getIotKeystore");
  } catch (e) {
    console.log("[!] could not hook AWSIotKeystoreHelper: " + e);
  }

  // Fallback: the app's own loadKeyStore — derive alias/password from cradleId.
  try {
    var C = Java.use("com.cradlewise.nini.core.mqtt.utils.CertificateUtilsV3");
    C.loadKeyStore.implementation = function (cradleId) {
      var ks = this.loadKeyStore(cradleId);
      console.log("[+] loadKeyStore(cradleId=" + cradleId + ") -> " + ks);
      if (ks) {
        try {
          var alias = cradleId + "_keystore_id";
          var pwd = this.getKeystorePassword(cradleId);
          dumpKeystore(ks, alias, pwd);
        } catch (e) {
          console.log("[!] fallback dump error: " + e);
        }
      }
      return ks;
    };
    console.log("[+] Hooked CertificateUtilsV3.loadKeyStore");
  } catch (e) {
    console.log("[!] could not hook CertificateUtilsV3 (ok if primary worked): " + e);
  }
});
