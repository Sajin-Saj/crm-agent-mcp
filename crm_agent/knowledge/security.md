# Security and Compliance (Acme CRM - invented demo company)

Acme CRM holds a SOC 2 Type II report, which is shared under NDA during a security review.

All data is encrypted in transit with TLS 1.2 or higher and at rest with AES-256. Access is controlled
with role-based access control (RBAC). Single sign-on with SAML and SCIM provisioning is available on the
Enterprise plan. Audit logs record sign-ins, permission changes and data exports, and are retained for one
year on Enterprise.

Customer data is hosted on AWS in the Mumbai region (ap-south-1) and backed up daily. Acme CRM complies
with the India Digital Personal Data Protection Act. Sub-processors are listed on the trust centre and
customers are notified before new sub-processors are added.
