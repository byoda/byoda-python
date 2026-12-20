/*
 * Generates and verifies X.509 alternative-signature (ITU-T X.509,
 * OIDs 2.5.29.72 to 2.5.29.74) test vectors with Bouncy Castle,
 * so that BYODA's Python implementation can be checked against an
 * independent one.
 *
 * Usage:
 *   java Vectors generate <dir>   writes bc-root.pem, bc-intermediate.pem,
 *                                  bc-leaf.pem, bc-leaf-csr.pem and
 *                                  bc-mldsa-keys.pem
 *   java Vectors verify <dir>      verifies the ECDSA and ML-DSA signatures
 *                                  of every certificate and every CSR
 *                                  (*-csr.pem) in <dir>; exit code 0 only
 *                                  if all verify
 *
 * Test material only: the keys written by "generate" are not secret.
 */

import java.io.File;
import java.io.FileReader;
import java.io.FileWriter;
import java.math.BigInteger;
import java.security.KeyPair;
import java.security.KeyPairGenerator;
import java.security.PublicKey;
import java.security.Security;
import java.security.spec.ECGenParameterSpec;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Date;
import java.util.HashMap;
import java.util.List;
import java.util.Map;

import org.bouncycastle.asn1.x500.X500Name;
import org.bouncycastle.asn1.x509.BasicConstraints;
import org.bouncycastle.asn1.x509.Extension;
import org.bouncycastle.asn1.x509.KeyUsage;
import org.bouncycastle.asn1.x509.SubjectAltPublicKeyInfo;
import org.bouncycastle.asn1.x509.SubjectPublicKeyInfo;
import org.bouncycastle.cert.X509CertificateHolder;
import org.bouncycastle.cert.X509v3CertificateBuilder;
import org.bouncycastle.cert.jcajce.JcaX509ExtensionUtils;
import org.bouncycastle.jce.provider.BouncyCastleProvider;
import org.bouncycastle.openssl.PEMParser;
import org.bouncycastle.openssl.jcajce.JcaPEMKeyConverter;
import org.bouncycastle.openssl.jcajce.JcaPEMWriter;
import org.bouncycastle.operator.ContentSigner;
import org.bouncycastle.operator.ContentVerifierProvider;
import org.bouncycastle.operator.jcajce.JcaContentSignerBuilder;
import org.bouncycastle.operator.jcajce.JcaContentVerifierProviderBuilder;
import org.bouncycastle.pkcs.PKCS10CertificationRequest;
import org.bouncycastle.pkcs.jcajce.JcaPKCS10CertificationRequestBuilder;

public class Vectors
{
    // Fixed validity so the vectors are stable: 2026-01-01 to 2036-01-01 UTC
    private static final Date NOT_BEFORE = new Date(1767225600000L);
    private static final Date NOT_AFTER = new Date(2082758400000L);

    private static final String EC_SIG = "SHA256withECDSA";
    private static final String MLDSA_SIG = "ML-DSA-65";

    public static void main(String[] args) throws Exception
    {
        Security.addProvider(new BouncyCastleProvider());

        if (args.length != 2)
        {
            System.err.println("usage: Vectors generate|verify <dir>");
            System.exit(2);
        }

        if (args[0].equals("generate"))
        {
            generate(new File(args[1]));
        }
        else if (args[0].equals("verify"))
        {
            System.exit(verify(new File(args[1])) ? 0 : 1);
        }
        else
        {
            System.err.println("unknown mode: " + args[0]);
            System.exit(2);
        }
    }

    private static KeyPair ecKeyPair() throws Exception
    {
        KeyPairGenerator gen = KeyPairGenerator.getInstance("EC", "BC");
        gen.initialize(new ECGenParameterSpec("secp256r1"));
        return gen.generateKeyPair();
    }

    private static KeyPair mldsaKeyPair() throws Exception
    {
        return KeyPairGenerator.getInstance(MLDSA_SIG, "BC")
            .generateKeyPair();
    }

    private static ContentSigner signer(String alg, KeyPair kp)
        throws Exception
    {
        return new JcaContentSignerBuilder(alg).setProvider("BC")
            .build(kp.getPrivate());
    }

    private static X509CertificateHolder issue(
        String subject, String issuer, long serial, KeyPair subjectEc,
        KeyPair subjectMldsa, KeyPair issuerEc, KeyPair issuerMldsa,
        PublicKey issuerEcPublic, boolean ca, int pathLen) throws Exception
    {
        JcaX509ExtensionUtils utils = new JcaX509ExtensionUtils();
        X509v3CertificateBuilder builder = new X509v3CertificateBuilder(
            new X500Name(issuer), BigInteger.valueOf(serial), NOT_BEFORE,
            NOT_AFTER, new X500Name(subject),
            SubjectPublicKeyInfo.getInstance(
                subjectEc.getPublic().getEncoded()));

        if (ca)
        {
            builder.addExtension(Extension.basicConstraints, true,
                new BasicConstraints(pathLen));
            builder.addExtension(Extension.keyUsage, true,
                new KeyUsage(KeyUsage.keyCertSign | KeyUsage.cRLSign
                    | KeyUsage.digitalSignature));
        }
        else
        {
            builder.addExtension(Extension.basicConstraints, true,
                new BasicConstraints(false));
            builder.addExtension(Extension.keyUsage, true,
                new KeyUsage(KeyUsage.digitalSignature
                    | KeyUsage.keyAgreement));
        }
        builder.addExtension(Extension.subjectKeyIdentifier, false,
            utils.createSubjectKeyIdentifier(subjectEc.getPublic()));
        builder.addExtension(Extension.authorityKeyIdentifier, false,
            utils.createAuthorityKeyIdentifier(issuerEcPublic));
        builder.addExtension(Extension.subjectAltPublicKeyInfo, false,
            new SubjectAltPublicKeyInfo(SubjectPublicKeyInfo.getInstance(
                subjectMldsa.getPublic().getEncoded())));

        return builder.build(signer(EC_SIG, issuerEc), false,
            signer(MLDSA_SIG, issuerMldsa));
    }

    private static void write(File file, Object... objects) throws Exception
    {
        try (JcaPEMWriter w = new JcaPEMWriter(new FileWriter(file)))
        {
            for (Object o : objects)
            {
                w.writeObject(o);
            }
        }
    }

    private static void generate(File dir) throws Exception
    {
        String rootDn = "CN=root-ca.test.net";
        String intDn = "CN=accounts-ca.test.net";
        String leafDn = "CN=leaf.test.net";

        KeyPair rootEc = ecKeyPair(), rootMl = mldsaKeyPair();
        KeyPair intEc = ecKeyPair(), intMl = mldsaKeyPair();
        KeyPair leafEc = ecKeyPair(), leafMl = mldsaKeyPair();

        X509CertificateHolder root = issue(rootDn, rootDn, 1, rootEc,
            rootMl, rootEc, rootMl, rootEc.getPublic(), true, 1);
        X509CertificateHolder inter = issue(intDn, rootDn, 2, intEc,
            intMl, rootEc, rootMl, rootEc.getPublic(), true, 0);
        X509CertificateHolder leaf = issue(leafDn, intDn, 3, leafEc,
            leafMl, intEc, intMl, intEc.getPublic(), false, 0);

        PKCS10CertificationRequest csr =
            new JcaPKCS10CertificationRequestBuilder(
                new X500Name(leafDn), leafEc.getPublic())
            .build(signer(EC_SIG, leafEc),
                SubjectPublicKeyInfo.getInstance(
                    leafMl.getPublic().getEncoded()),
                signer(MLDSA_SIG, leafMl));

        write(new File(dir, "bc-root.pem"), root);
        write(new File(dir, "bc-intermediate.pem"), inter);
        write(new File(dir, "bc-leaf.pem"), leaf);
        write(new File(dir, "bc-leaf-csr.pem"), csr);
        // Root, intermediate and leaf ML-DSA private keys, in that order
        write(new File(dir, "bc-mldsa-keys.pem"), rootMl.getPrivate(),
            intMl.getPrivate(), leafMl.getPrivate());
    }

    private static PublicKey publicKey(SubjectPublicKeyInfo spki)
        throws Exception
    {
        return new JcaPEMKeyConverter().setProvider("BC").getPublicKey(spki);
    }

    private static PublicKey altPublicKey(X509CertificateHolder cert)
        throws Exception
    {
        SubjectAltPublicKeyInfo alt =
            SubjectAltPublicKeyInfo.fromExtensions(cert.getExtensions());
        if (alt == null)
        {
            throw new IllegalArgumentException(
                "no subjectAltPublicKeyInfo in " + cert.getSubject());
        }
        return publicKey(new SubjectPublicKeyInfo(
            alt.getAlgorithm(), alt.getSubjectAltPublicKey()));
    }

    private static ContentVerifierProvider verifier(PublicKey key)
        throws Exception
    {
        return new JcaContentVerifierProviderBuilder().setProvider("BC")
            .build(key);
    }

    private static boolean verify(File dir) throws Exception
    {
        List<X509CertificateHolder> certs = new ArrayList<>();
        List<PKCS10CertificationRequest> csrs = new ArrayList<>();
        File[] files = dir.listFiles((d, n) -> n.endsWith(".pem"));
        Arrays.sort(files);

        for (File f : files)
        {
            try (PEMParser p = new PEMParser(new FileReader(f)))
            {
                Object o;
                while ((o = p.readObject()) != null)
                {
                    if (o instanceof X509CertificateHolder)
                    {
                        certs.add((X509CertificateHolder) o);
                    }
                    else if (o instanceof PKCS10CertificationRequest)
                    {
                        csrs.add((PKCS10CertificationRequest) o);
                    }
                }
            }
        }

        Map<X500Name, X509CertificateHolder> bySubject = new HashMap<>();
        for (X509CertificateHolder c : certs)
        {
            bySubject.put(c.getSubject(), c);
        }

        boolean ok = !certs.isEmpty() || !csrs.isEmpty();
        for (X509CertificateHolder c : certs)
        {
            X509CertificateHolder issuer = bySubject.get(c.getIssuer());
            if (issuer == null)
            {
                System.out.println("FAIL " + c.getSubject()
                    + ": issuer " + c.getIssuer() + " not found");
                ok = false;
                continue;
            }
            boolean ecOk = c.isSignatureValid(
                verifier(publicKey(issuer.getSubjectPublicKeyInfo())));
            boolean mlOk = c.isAlternativeSignatureValid(
                verifier(altPublicKey(issuer)));
            System.out.println((ecOk && mlOk ? "OK   " : "FAIL ")
                + "cert " + c.getSubject() + " ecdsa=" + ecOk
                + " ml-dsa=" + mlOk);
            ok &= ecOk && mlOk;
        }

        for (PKCS10CertificationRequest r : csrs)
        {
            boolean ecOk = r.isSignatureValid(
                verifier(publicKey(r.getSubjectPublicKeyInfo())));
            boolean mlOk = r.hasAltPublicKey()
                && r.isAltSignatureValid(verifier(publicKey(
                    SubjectPublicKeyInfo.getInstance(r.getAttributes(
                        Extension.subjectAltPublicKeyInfo)[0]
                        .getAttrValues().getObjectAt(0)))));
            System.out.println((ecOk && mlOk ? "OK   " : "FAIL ")
                + "csr  " + r.getSubject() + " ecdsa=" + ecOk
                + " ml-dsa=" + mlOk);
            ok &= ecOk && mlOk;
        }

        return ok;
    }
}
