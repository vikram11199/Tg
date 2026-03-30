export default function handler(req, res) {
  const q = (req.query.q || "").toLowerCase();

  // 🔥 test data (temporary)
  const data = [
    { u: "rahul123", n: "Rahul Kumar", e: "rahul@gmail.com", t: "+91xxxx" },
    { u: "aman99", n: "Aman Singh", e: "aman@gmail.com", t: "+91yyyy" }
  ];

  const results = data.filter(user =>
    user.n.toLowerCase().includes(q) ||
    user.u.toLowerCase().includes(q)
  );

  res.status(200).json(results);
}
