const fs = require("fs");

module.exports = (req, res) => {
  const q = (req.query.q || "").toLowerCase();

  const data = fs.readFileSync("data.json", "utf-8").split("\n");

  let results = [];

  for (let line of data) {
    try {
      let user = JSON.parse(line);

      if (
        user.n?.toLowerCase().includes(q) ||
        user.u?.toLowerCase().includes(q) ||
        user.e?.toLowerCase().includes(q)
      ) {
        results.push(user);
        if (results.length >= 10) break;
      }
    } catch {}
  }

  res.status(200).json(results);
};
